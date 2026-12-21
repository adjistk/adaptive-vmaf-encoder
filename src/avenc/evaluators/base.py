"""VMAF 评估器公共接口、前置校验、JSON 解析与 smoke test。"""

from __future__ import annotations

import json
import math
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from avenc.errors import AvencError, EvaluatorError
from avenc.evaluators.stats import expected_scored_frames
from avenc.models.environment import RuntimeEnvironment, SmokeTestResult
from avenc.models.media_info import MediaInfo
from avenc.models.quality_result import FrameScore, VmafBackend, VmafResult
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

PTS_NORMALIZATION_DESC = "setpts=PTS-STARTPTS applied to both reference and distorted inputs before libvmaf"


def _parse_time_base(value: str | None) -> float | None:
    """解析 ffprobe time_base（如 "1/1000"）为秒数；缺失或非法返回 None。"""
    if not value or "/" not in value:
        return None
    num_s, den_s = value.split("/", 1)
    try:
        num = int(num_s)
        den = int(den_s)
    except ValueError:
        return None
    if den == 0:
        return None
    return num / den


class EvaluatorCapabilities(BaseModel):
    backend: VmafBackend
    name: str
    filter_name: str
    available: bool = False
    code: str = ""
    reason: str = ""
    supported_pixel_formats: list[str] = Field(default_factory=list)
    smoke_test: SmokeTestResult | None = None
    notes: list[str] = Field(default_factory=list)


class VmafRequest(BaseModel):
    reference_path: str
    distorted_path: str
    log_path: str
    model: str = "version=vmaf_v0.6.1"
    n_subsample: int = 1
    threads: int = 0
    timeout: float | None = None
    reference_info: MediaInfo | None = None
    distorted_info: MediaInfo | None = None
    expected_frame_count: int | None = None


@runtime_checkable
class VmafEvaluator(Protocol):
    name: str
    backend: VmafBackend

    def detect_capabilities(self, env: RuntimeEnvironment) -> EvaluatorCapabilities: ...
    def validate_input_pair(self, distorted: MediaInfo, reference: MediaInfo) -> None: ...
    def evaluate(self, request: VmafRequest) -> VmafResult: ...


def estimate_frame_count(info: MediaInfo) -> int | None:
    video = info.primary_video
    if video is None:
        return None
    if video.nb_frames and video.nb_frames > 0:
        return video.nb_frames
    if video.fps > 0:
        duration = video.duration or info.duration
        if duration and duration > 0:
            return int(round(duration * video.fps))
    return None


def video_duration(info: MediaInfo) -> float:
    video = info.primary_video
    if video is not None and video.duration and video.duration > 0:
        return video.duration
    return info.duration


def parse_vmaf_log_json(data: dict[str, Any]) -> tuple[list[FrameScore], dict[str, float]]:
    """解析 FFmpeg libvmaf 的 JSON 日志。"""
    if not isinstance(data, dict):
        raise EvaluatorError("vmaf_json_invalid", "VMAF 日志 JSON 顶层不是对象")
    frames_raw = data.get("frames")
    if not isinstance(frames_raw, list) or not frames_raw:
        raise EvaluatorError("vmaf_no_frames", "VMAF 日志中没有逐帧分数（frames 为空或缺失）")
    frames: list[FrameScore] = []
    for raw in frames_raw:
        if not isinstance(raw, dict):
            continue
        metrics = raw.get("metrics")
        if not isinstance(metrics, dict) or "vmaf" not in metrics:
            continue
        try:
            vmaf_value = float(metrics["vmaf"])
        except (TypeError, ValueError):
            continue
        frame_num_raw = raw.get("frameNum", raw.get("frame_num", len(frames)))
        pts_raw = raw.get("pts", None)
        try:
            frame_num = int(frame_num_raw) if frame_num_raw is not None else len(frames)
        except (TypeError, ValueError):
            frame_num = len(frames)
        pts: float | None = None
        if isinstance(pts_raw, (int, float)):
            pts = float(pts_raw)
        frames.append(FrameScore(frame_num=frame_num, pts=pts, vmaf=vmaf_value))
    if not frames:
        raise EvaluatorError("vmaf_no_frames", "VMAF 日志中没有可解析的 vmaf 逐帧指标")
    pooled: dict[str, float] = {}
    pooled_raw = data.get("pooled_metrics")
    if isinstance(pooled_raw, dict):
        vmaf_pooled = pooled_raw.get("vmaf")
        if isinstance(vmaf_pooled, dict):
            for key, value in vmaf_pooled.items():
                if isinstance(value, (int, float)):
                    pooled[str(key)] = float(value)
    return frames, pooled


class BaseVmafEvaluator:
    """CPU / CUDA VMAF 评估器公共逻辑。"""

    backend: VmafBackend = "cpu"
    name: str = "libvmaf_cpu"
    filter_name: str = "libvmaf"
    supported_pixel_formats: list[str] = []

    def __init__(
        self,
        runner: ProcessRunner,
        ffmpeg: FFmpegService | None = None,
        ffprobe: FFprobeService | None = None,
        *,
        allow_pixel_format_conversion: bool = False,
        threads: int = 0,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.runner = runner
        self.ffmpeg = ffmpeg or FFmpegService(runner)
        self.ffprobe = ffprobe or FFprobeService(runner)
        self.allow_pixel_format_conversion = allow_pixel_format_conversion
        self.threads = threads
        self.timeout = timeout
        self.cancel_event = cancel_event

    # ---- 子类实现 ----
    def detect_capabilities(self, env: RuntimeEnvironment) -> EvaluatorCapabilities:
        raise NotImplementedError

    def build_input_args(self, request: VmafRequest, pix_fmt_cuda: str | None = None) -> list[str]:
        raise NotImplementedError

    def build_filtergraph(self, request: VmafRequest, log_filename: str, pix_fmt_cuda: str | None = None) -> str:
        raise NotImplementedError

    def validate_backend_pixel_format(self, distorted: MediaInfo, reference: MediaInfo) -> str | None:
        """校验后端像素格式支持；CUDA 返回需要送入滤镜的格式，CPU 返回 None。"""
        return None

    def decoder_name(self) -> str:
        return "software"

    # ---- 公共校验 ----
    def validate_input_pair(self, distorted: MediaInfo, reference: MediaInfo) -> None:
        dist_video = distorted.primary_video
        ref_video = reference.primary_video
        if dist_video is None or ref_video is None:
            raise EvaluatorError("vmaf_timeline_mismatch", "参考或失真视频缺少主视频流")
        if (dist_video.width, dist_video.height) != (ref_video.width, ref_video.height):
            raise EvaluatorError(
                "vmaf_timeline_mismatch",
                f"分辨率不一致：失真 {dist_video.width}x{dist_video.height}，参考 {ref_video.width}x{ref_video.height}；"
                "按规范不会为得到分数而擅自缩放",
                details={"distorted": [dist_video.width, dist_video.height], "reference": [ref_video.width, ref_video.height]},
            )
        if dist_video.fps > 0 and ref_video.fps > 0:
            rel = abs(dist_video.fps - ref_video.fps) / max(dist_video.fps, ref_video.fps)
            if rel > 0.001:
                raise EvaluatorError(
                    "vmaf_timeline_mismatch",
                    f"帧率不一致：失真 {dist_video.fps:.4f} fps，参考 {ref_video.fps:.4f} fps",
                    details={"distorted_fps": dist_video.fps, "reference_fps": ref_video.fps},
                )
        fps = ref_video.fps if ref_video.fps > 0 else (dist_video.fps if dist_video.fps > 0 else 30.0)
        # PTS 起点：允许半帧以内的封装/取整误差，超过则说明两个输入时间轴未对齐
        if dist_video.start_time is not None and ref_video.start_time is not None:
            start_tolerance = max(0.001, 0.5 / fps)
            start_delta = abs(dist_video.start_time - ref_video.start_time)
            if start_delta > start_tolerance:
                raise EvaluatorError(
                    "vmaf_timeline_mismatch",
                    f"PTS 起点不一致：失真 {dist_video.start_time:.3f}s，参考 {ref_video.start_time:.3f}s"
                    f"（容差 {start_tolerance:.3f}s）",
                    details={
                        "distorted_start_time": dist_video.start_time,
                        "reference_start_time": ref_video.start_time,
                        "tolerance_seconds": start_tolerance,
                    },
                )
        dist_time_base = _parse_time_base(dist_video.time_base)
        ref_time_base = _parse_time_base(ref_video.time_base)
        if (
            dist_time_base is not None
            and ref_time_base is not None
            and not math.isclose(dist_time_base, ref_time_base, rel_tol=1e-6, abs_tol=1e-12)
        ):
            raise EvaluatorError(
                "vmaf_timeline_mismatch",
                f"时间基不一致：失真 {dist_video.time_base}，参考 {ref_video.time_base}",
                details={
                    "distorted_time_base": dist_video.time_base,
                    "reference_time_base": ref_video.time_base,
                },
            )
        # 仅在双侧都有可靠 nb_frames 时做帧数拦截；缺失时交给评分后的分层计数校验，
        # 避免容器时长估算误差造成前置误报。
        dist_frames = dist_video.nb_frames if dist_video.nb_frames and dist_video.nb_frames > 0 else None
        ref_frames = ref_video.nb_frames if ref_video.nb_frames and ref_video.nb_frames > 0 else None
        if dist_frames is not None and ref_frames is not None and abs(dist_frames - ref_frames) > 1:
            raise EvaluatorError(
                "vmaf_frame_count_mismatch",
                f"参考与失真视频帧数不一致：失真 {dist_frames}，参考 {ref_frames}",
                details={"distorted_frames": dist_frames, "reference_frames": ref_frames},
            )
        dist_dur = video_duration(distorted)
        ref_dur = video_duration(reference)
        tolerance = max(0.1, 1.5 / fps)
        if dist_dur > 0 and ref_dur > 0 and abs(dist_dur - ref_dur) > tolerance:
            raise EvaluatorError(
                "vmaf_timeline_mismatch",
                f"时长不一致：失真 {dist_dur:.3f}s，参考 {ref_dur:.3f}s（容差 {tolerance:.3f}s）",
                details={"distorted_duration": dist_dur, "reference_duration": ref_dur},
            )
        if dist_video.pix_fmt != ref_video.pix_fmt:
            if self.allow_pixel_format_conversion:
                return
            raise EvaluatorError(
                "vmaf_pixel_format_mismatch",
                f"像素格式不一致：失真 {dist_video.pix_fmt}，参考 {ref_video.pix_fmt}；"
                "未授权像素格式/位深转换（allow_implicit_pixel_depth_conversion=false）",
                details={"distorted_pix_fmt": dist_video.pix_fmt, "reference_pix_fmt": ref_video.pix_fmt},
            )
        if self.backend != "cuda" and dist_video.pix_fmt not in self.supported_pixel_formats:
            raise EvaluatorError(
                "vmaf_pixel_format_unsupported",
                f"{self.name} 不支持像素格式 {dist_video.pix_fmt}（支持：{', '.join(self.supported_pixel_formats)}）",
                details={"pix_fmt": dist_video.pix_fmt, "supported": self.supported_pixel_formats},
            )
        for attr, label in (
            ("color_transfer", "color_transfer"),
            ("color_primaries", "color_primaries"),
            ("color_space", "color_space"),
        ):
            dist_val = getattr(dist_video, attr)
            ref_val = getattr(ref_video, attr)
            if dist_val and ref_val and dist_val != ref_val:
                raise EvaluatorError(
                    "vmaf_timeline_mismatch",
                    f"色彩配置不一致（{label}）：失真 {dist_val}，参考 {ref_val}；不同色彩模型结果不得混用",
                    details={"attribute": label, "distorted": dist_val, "reference": ref_val},
                )
        self.validate_backend_pixel_format(distorted, reference)

    def _probe_if_needed(self, path: Path, info: MediaInfo | None) -> MediaInfo:
        if info is not None:
            return info
        return self.ffprobe.probe(path)

    def evaluate(self, request: VmafRequest) -> VmafResult:
        reference_path = Path(request.reference_path)
        distorted_path = Path(request.distorted_path)
        if not reference_path.exists():
            raise EvaluatorError("vmaf_failed", f"参考视频不存在：{reference_path}")
        if not distorted_path.exists():
            raise EvaluatorError("vmaf_failed", f"失真视频不存在：{distorted_path}")
        ref_info = self._probe_if_needed(reference_path, request.reference_info)
        dist_info = self._probe_if_needed(distorted_path, request.distorted_info)
        # 回填探测结果，供子类按输入实际 codec 选择解码链等下游逻辑使用
        request.reference_info = ref_info
        request.distorted_info = dist_info
        self.validate_input_pair(dist_info, ref_info)
        pix_fmt_cuda = self.validate_backend_pixel_format(dist_info, ref_info) if self.backend == "cuda" else None

        log_path = Path(request.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists():
            try:
                log_path.unlink()
            except OSError:
                pass
        log_filename = log_path.name
        stderr_log = log_path.with_suffix(log_path.suffix + ".stderr.log")

        executable = self.ffmpeg.executable
        if not executable:
            raise EvaluatorError("ffmpeg_missing", "未找到 ffmpeg，无法执行 VMAF 评估")
        args = [
            executable,
            *self.ffmpeg.build_base_args(),
            *self.build_input_args(request, pix_fmt_cuda),
            "-lavfi",
            self.build_filtergraph(request, log_filename, pix_fmt_cuda),
            "-f",
            "null",
            "-",
        ]
        started = time.monotonic()
        result = self.runner.run(
            args,
            timeout=request.timeout or self.timeout,
            cwd=log_path.parent,
            stderr_log_path=stderr_log,
            cancel_event=self.cancel_event,
        )
        elapsed = time.monotonic() - started
        if result.cancelled:
            raise AvencError("cancelled", "VMAF 评估被取消")
        if result.timed_out:
            raise AvencError("process_timeout", "VMAF 评估超时")
        if not result.ok:
            raise EvaluatorError(
                "vmaf_failed",
                f"VMAF 评估进程失败（returncode={result.returncode}，分类={result.failure_category}）",
                details={
                    "backend": self.backend,
                    "command": args,
                    "stderr_tail": result.stderr_tail[-4000:],
                    "stderr_log_path": str(stderr_log),
                },
            )
        if not log_path.exists():
            raise EvaluatorError(
                "vmaf_json_invalid",
                f"VMAF 进程退出码为 0 但未生成日志 JSON：{log_path}",
                details={"command": args, "stderr_tail": result.stderr_tail[-2000:]},
            )
        try:
            with open(log_path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            raise EvaluatorError(
                "vmaf_json_invalid", f"VMAF 日志 JSON 解析失败：{exc}", details={"log_path": str(log_path)}
            ) from exc
        frames, pooled = parse_vmaf_log_json(raw)
        self._check_scored_frame_count(
            frames,
            dist_info,
            request.n_subsample,
            request.expected_frame_count,
            reference_path=reference_path,
            distorted_path=distorted_path,
        )
        video = dist_info.primary_video
        return VmafResult(
            backend=self.backend,
            model=request.model,
            n_subsample=request.n_subsample,
            reference_path=str(reference_path),
            distorted_path=str(distorted_path),
            frames=frames,
            pooled_metrics=pooled,
            log_path=str(log_path),
            decoder=self.decoder_name(),
            pts_normalization=PTS_NORMALIZATION_DESC,
            pixel_format=video.pix_fmt if video else None,
            duration_seconds=round(elapsed, 3),
            created_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
            raw_command=args,
        )

    def _video_item_counts(
        self,
        reference_path: Path | None,
        distorted_path: Path | None,
        *,
        decoded: bool,
    ) -> tuple[int | None, int | None]:
        if reference_path is None or distorted_path is None:
            return None, None
        counter = self.ffprobe.count_video_frames if decoded else self.ffprobe.count_video_packets
        return counter(reference_path, strict=True), counter(distorted_path, strict=True)

    @staticmethod
    def _frame_alignment_confirmed(
        actual: int,
        n_subsample: int,
        reference_count: int | None,
        distorted_count: int | None,
    ) -> bool:
        """参考/失真实际计数完全一致，且与 VMAF 实际评分帧数精确自洽时确认时间线对齐。"""
        if reference_count is None or distorted_count is None:
            return False
        if reference_count <= 0 or distorted_count <= 0:
            return False
        if reference_count != distorted_count:
            return False
        return actual == expected_scored_frames(distorted_count, n_subsample)

    def _check_scored_frame_count(
        self,
        frames: list[FrameScore],
        dist_info: MediaInfo,
        n_subsample: int,
        expected_frame_count: int | None,
        *,
        reference_path: Path | None = None,
        distorted_path: Path | None = None,
    ) -> None:
        total = expected_frame_count or estimate_frame_count(dist_info)
        if total is None or total <= 0:
            return
        expected = expected_scored_frames(total, n_subsample)
        actual = len(frames)
        # 容器估算帧数可能有 ±1 帧误差；偏差超过 1 帧即视为帧数不匹配，拒绝伪造分数。
        if abs(actual - expected) <= 1:
            return
        # 估算值不可靠时（如 MKV 片尾片段容器时长虚高）分层回退确认：
        # 1) 仅解封装比对参考/失真 packet 数；2) 完整解码比对实际帧数（权威兜底）。
        ref_packets, dist_packets = self._video_item_counts(
            reference_path, distorted_path, decoded=False
        )
        if self._frame_alignment_confirmed(actual, n_subsample, ref_packets, dist_packets):
            return
        ref_decoded, dist_decoded = self._video_item_counts(
            reference_path, distorted_path, decoded=True
        )
        if self._frame_alignment_confirmed(actual, n_subsample, ref_decoded, dist_decoded):
            return
        counts = {
            "reference_packets": ref_packets,
            "distorted_packets": dist_packets,
            "reference_decoded_frames": ref_decoded,
            "distorted_decoded_frames": dist_decoded,
        }
        if any(value is None for value in counts.values()):
            raise EvaluatorError(
                "ffprobe_failed",
                "无法通过 packet 计数或解码计数确认参考/失真片段帧对齐",
                details={"actual": actual, "expected": expected, "total_estimate": total, **counts},
            )
        raise EvaluatorError(
            "vmaf_frame_count_mismatch",
            f"VMAF 参与评分帧数 {actual} 与期望 {expected} 不一致（总帧数≈{total}，n_subsample={n_subsample}）",
            details={
                "actual": actual,
                "expected": expected,
                "total_estimate": total,
                "n_subsample": n_subsample,
                **counts,
            },
        )

    # ---- 公共 smoke test 素材生成 ----
    def create_smoke_pair(self, workspace: Path) -> tuple[Path, Path]:
        """生成用于 VMAF smoke test 的小型参考/失真视频对。"""
        executable = self.ffmpeg.executable
        if not executable:
            raise EvaluatorError("ffmpeg_missing", "未找到 ffmpeg")
        workspace.mkdir(parents=True, exist_ok=True)
        ref_path = workspace / "smoke_ref.mkv"
        dist_path = workspace / "smoke_dist.mkv"
        base = ["-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=2", "-an", "-sn", "-dn"]
        # 参考：无损 H.264（可被 NVDEC 硬件解码，也可用于 CPU 评估）
        ref_cmd = [
            executable,
            *self.ffmpeg.build_base_args(),
            *base,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-qp",
            "0",
            "-pix_fmt",
            "yuv420p",
            str(ref_path),
        ]
        ref_res = self.runner.run(ref_cmd, timeout=120)
        if not ref_res.ok:
            # 回退到 ffv1（CPU 解码）
            ref_cmd = [
                executable,
                *self.ffmpeg.build_base_args(),
                *base,
                "-c:v",
                "ffv1",
                "-pix_fmt",
                "yuv420p",
                str(ref_path),
            ]
            ref_res2 = self.runner.run(ref_cmd, timeout=120)
            if not ref_res2.ok:
                raise EvaluatorError(
                    "vmaf_smoke_test_failed",
                    "无法生成 smoke test 参考素材",
                    details={"stderr": ref_res2.stderr_tail[-2000:]},
                )
        dist_cmd = [
            executable,
            *self.ffmpeg.build_base_args(),
            *base,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            "-pix_fmt",
            "yuv420p",
            str(dist_path),
        ]
        dist_res = self.runner.run(dist_cmd, timeout=120)
        if not dist_res.ok:
            dist_cmd = [
                executable,
                *self.ffmpeg.build_base_args(),
                *base,
                "-c:v",
                "mpeg4",
                "-q:v",
                "12",
                "-pix_fmt",
                "yuv420p",
                str(dist_path),
            ]
            dist_res2 = self.runner.run(dist_cmd, timeout=120)
            if not dist_res2.ok:
                raise EvaluatorError(
                    "vmaf_smoke_test_failed",
                    "无法生成 smoke test 失真素材",
                    details={"stderr": dist_res2.stderr_tail[-2000:]},
                )
        return ref_path, dist_path

    def run_smoke_test(self, workspace: Path) -> SmokeTestResult:
        started = time.monotonic()
        try:
            ref_path, dist_path = self.create_smoke_pair(workspace / "pair")
            request = VmafRequest(
                reference_path=str(ref_path),
                distorted_path=str(dist_path),
                log_path=str(workspace / "smoke_vmaf.json"),
                model="version=vmaf_v0.6.1",
                n_subsample=2,
                threads=self.threads,
                timeout=180,
            )
            result = self.evaluate(request)
            elapsed = time.monotonic() - started
            if result.frame_count <= 0:
                return SmokeTestResult(
                    ok=False,
                    code="vmaf_smoke_test_failed",
                    message="VMAF smoke test 没有返回逐帧分数",
                    elapsed_seconds=elapsed,
                )
            mean = sum(f.vmaf for f in result.frames) / len(result.frames)
            return SmokeTestResult(
                ok=True,
                message=f"VMAF smoke test 成功：{result.frame_count} 帧，mean={mean:.2f}，backend={self.backend}",
                command=result.raw_command,
                elapsed_seconds=round(elapsed, 3),
                output_path=result.log_path,
                details={"mean_vmaf": round(mean, 3), "frame_count": result.frame_count, "decoder": result.decoder},
            )
        except AvencError as exc:
            return SmokeTestResult(
                ok=False,
                code=exc.code if exc.code in {"vmaf_cuda_unavailable", "vmaf_smoke_test_failed", "vmaf_failed", "vmaf_pixel_format_unsupported"} else "vmaf_smoke_test_failed",
                message=exc.message,
                elapsed_seconds=round(time.monotonic() - started, 3),
                details={"hint": exc.hint, "details": exc.details},
            )

    def detect_with_smoke(
        self,
        *,
        available: bool,
        code: str,
        reason: str,
        notes: list[str] | None = None,
    ) -> EvaluatorCapabilities:
        caps = EvaluatorCapabilities(
            backend=self.backend,
            name=self.name,
            filter_name=self.filter_name,
            available=available,
            code=code,
            reason=reason,
            supported_pixel_formats=list(self.supported_pixel_formats),
            notes=list(notes or []),
        )
        if not available:
            return caps
        with tempfile.TemporaryDirectory(prefix="avenc_vmaf_smoke_") as tmp:
            smoke = self.run_smoke_test(Path(tmp))
        caps.smoke_test = smoke
        caps.available = smoke.ok
        if not smoke.ok:
            caps.code = smoke.code or "vmaf_smoke_test_failed"
            caps.reason = smoke.message
        return caps


def round_metric(value: float, digits: int = 3) -> float:
    return float(round(value, digits))


def frames_mean(frames: list[FrameScore]) -> float:
    if not frames:
        return math.nan
    return sum(f.vmaf for f in frames) / len(frames)
