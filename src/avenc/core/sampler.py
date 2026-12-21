"""确定性抽样方案与参考样本缓存。

规划规则：
- 搜索样本：按视频时长选择区间数量（<10min 5，10~60min 8，1~2h 10，>2h 16），
  每段 segment_duration 秒，均匀覆盖全片并满足 min_segment_gap；
  视频不足以容纳目标数量时减少区间数，绝不产生越界时间段。
- 验证样本：与搜索样本完全不重叠，均匀覆盖，默认 10 段。
- 扩大抽样：默认 40 段（配置 30~50），优先覆盖异常区间及其邻近位置，其余均匀覆盖。
- 全部规划为纯函数、确定性，无随机数。
"""

from __future__ import annotations

import math
import os
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from avenc import __version__
from avenc.errors import AvencError
from avenc.models.encode_config import AppConfig
from avenc.models.media_info import MediaInfo
from avenc.models.sampling import (
    CachedSample,
    SampleManifest,
    SamplePlan,
    SampleSegment,
)
from avenc.paths import AppPaths
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.json_store import atomic_write_json
from avenc.services.output_manager import build_reference_extract_command
from avenc.services.process_runner import ProcessRunner

EPSILON = 1e-6


def reference_codec_label(codec_name: str | None) -> str:
    """把参考片段实际编码器映射为稳定标签，用于缓存上下文与 manifest。"""
    if codec_name == "ffv1":
        return "ffv1-lossless"
    if codec_name == "hevc":
        return "libx265-lossless"
    return codec_name or "unknown"


def search_segment_count(duration: float) -> int:
    """按视频时长决定搜索阶段初始区间数量。"""
    if duration < 10 * 60:
        return 5
    if duration < 60 * 60:
        return 8
    if duration < 2 * 60 * 60:
        return 10
    return 16


def _clamp_start(start: float, duration: float, seg_len: float) -> float:
    max_start = max(0.0, duration - seg_len)
    value = max(0.0, min(start, max_start))
    rounded = round(value, 3)
    if rounded + seg_len > duration + EPSILON:
        rounded = math.floor(max_start * 1000) / 1000.0
    return max(0.0, rounded)


def _uniform_candidates(duration: float, seg_len: float) -> list[float]:
    """在整个时长内生成互不重叠的高密度均匀候选起点（间距 = duration / n >= seg_len）。"""
    if duration < seg_len - EPSILON or duration <= 0 or seg_len <= 0:
        return []
    effective_len = min(seg_len, duration)
    count = max(1, int(math.floor(duration / effective_len + 1e-9)))
    spacing = duration / count
    candidates: list[float] = []
    for index in range(count):
        start = _clamp_start(index * spacing + (spacing - effective_len) / 2.0, duration, effective_len)
        if start not in candidates:
            candidates.append(start)
    return candidates


def _pick_evenly(candidates: list[float], count: int) -> list[float]:
    if count <= 0 or not candidates:
        return []
    if len(candidates) <= count:
        return list(candidates)
    if count == 1:
        return [candidates[len(candidates) // 2]]
    indices: list[int] = []
    for j in range(count):
        idx = round(j * (len(candidates) - 1) / (count - 1))
        if idx not in indices:
            indices.append(idx)
    return [candidates[i] for i in indices]


def _overlaps(start: float, seg_len: float, intervals: list[tuple[float, float]]) -> bool:
    end = start + seg_len
    for f_start, f_end in intervals:
        if start < f_end - EPSILON and f_start < end - EPSILON:
            return True
    return False


def plan_search_samples(duration: float, source_fingerprint: str, config: AppConfig) -> SamplePlan:
    if duration <= 0:
        raise AvencError("vmaf_duration_mismatch", "视频时长必须大于 0")
    seg_setting = config.sampling.segment_duration
    seg_len = min(seg_setting, duration)
    if duration <= seg_setting + EPSILON:
        segments = [
            SampleSegment(index=0, start=0.0, duration=round(duration, 3), reason="whole_short_video")
        ]
        return SamplePlan(
            kind="search",
            source_fingerprint=source_fingerprint,
            segment_duration=seg_setting,
            n_subsample=config.sampling.initial_subsample,
            segments=segments,
        )
    target = search_segment_count(duration)
    gap = config.sampling.min_segment_gap
    if gap > 0:
        max_fit = int((duration - seg_len) // (seg_len + gap)) + 1
    else:
        max_fit = int(duration // seg_len)
    count = max(1, min(target, max_fit))
    if count == 1:
        starts = [_clamp_start((duration - seg_len) / 2.0, duration, seg_len)]
    else:
        spacing = (duration - seg_len) / (count - 1)
        starts = [_clamp_start(i * spacing, duration, seg_len) for i in range(count)]
    # 去重并保持确定性
    unique_starts: list[float] = []
    for start in starts:
        if start not in unique_starts:
            unique_starts.append(start)
    segments = [
        SampleSegment(index=idx, start=start, duration=round(seg_len, 3), reason="uniform")
        for idx, start in enumerate(unique_starts)
    ]
    return SamplePlan(
        kind="search",
        source_fingerprint=source_fingerprint,
        segment_duration=seg_setting,
        n_subsample=config.sampling.initial_subsample,
        segments=segments,
    )


def _forbidden_from_plan(plan: SamplePlan | None) -> list[tuple[float, float]]:
    if plan is None:
        return []
    return [(seg.start, seg.end) for seg in plan.segments]


def plan_verification_samples(
    duration: float,
    source_fingerprint: str,
    config: AppConfig,
    search_plan: SamplePlan | None,
) -> SamplePlan:
    """独立验证样本：与搜索样本完全不重叠，均匀分布。"""
    if duration <= 0:
        raise AvencError("vmaf_duration_mismatch", "视频时长必须大于 0")
    seg_len = min(config.sampling.segment_duration, duration)
    forbidden = _forbidden_from_plan(search_plan)
    candidates = [
        start for start in _uniform_candidates(duration, seg_len) if not _overlaps(start, seg_len, forbidden)
    ]
    chosen = _pick_evenly(candidates, config.sampling.verification_segments)
    segments = [
        SampleSegment(index=idx, start=start, duration=round(seg_len, 3), reason="uniform")
        for idx, start in enumerate(chosen)
    ]
    return SamplePlan(
        kind="verification",
        source_fingerprint=source_fingerprint,
        segment_duration=config.sampling.segment_duration,
        n_subsample=config.sampling.initial_subsample,
        segments=segments,
    )


def plan_expanded_samples(
    duration: float,
    source_fingerprint: str,
    config: AppConfig,
    anomaly_starts: list[float],
) -> SamplePlan:
    """扩大抽样：优先覆盖异常区间及其邻近位置，其余均匀覆盖，默认 40 段（n_subsample=1）。"""
    if duration <= 0:
        raise AvencError("vmaf_duration_mismatch", "视频时长必须大于 0")
    seg_len = min(config.sampling.segment_duration, duration)
    target = config.sampling.expanded_segments
    chosen: list[tuple[float, str]] = []
    intervals: list[tuple[float, float]] = []

    def try_add(start: float, reason: str) -> bool:
        clamped = _clamp_start(start, duration, seg_len)
        if _overlaps(clamped, seg_len, intervals):
            return False
        chosen.append((clamped, reason))
        intervals.append((clamped, clamped + seg_len))
        return True

    for anomaly_start in sorted(anomaly_starts):
        try_add(anomaly_start, "anomaly")
        try_add(anomaly_start - seg_len, "near_anomaly")
        try_add(anomaly_start + seg_len, "near_anomaly")

    if len(chosen) < target:
        candidates = [
            start
            for start in _uniform_candidates(duration, seg_len)
            if not _overlaps(start, seg_len, intervals)
        ]
        for start in _pick_evenly(candidates, target - len(chosen)):
            if not _overlaps(start, seg_len, intervals):
                chosen.append((start, "uniform"))
                intervals.append((start, start + seg_len))

    chosen.sort(key=lambda item: (item[0], item[1]))
    segments = [
        SampleSegment(index=idx, start=round(start, 3), duration=round(seg_len, 3), reason=reason)
        for idx, (start, reason) in enumerate(chosen)
    ]
    return SamplePlan(
        kind="expanded",
        source_fingerprint=source_fingerprint,
        segment_duration=config.sampling.segment_duration,
        n_subsample=config.sampling.expanded_subsample,
        segments=segments,
    )


class SampleMaterializer:
    """将抽样的参考片段（无损 FFV1）缓存到 temp/samples/<source_fingerprint>/ 并维护清单。"""

    def __init__(
        self,
        config: AppConfig,
        paths: AppPaths,
        runner: ProcessRunner,
        ffmpeg: FFmpegService,
        ffprobe: FFprobeService,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self.runner = runner
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.cancel_event = cancel_event

    def manifest_path(self, plan: SamplePlan) -> Path:
        sample_dir = self.paths.sample_dir(plan.source_fingerprint)
        return sample_dir / f"manifest_{plan.kind}_{plan.plan_fingerprint[:16]}.json"

    def load_manifest(self, plan: SamplePlan) -> SampleManifest | None:
        path = self.manifest_path(plan)
        if not path.exists():
            return None
        try:
            manifest = SampleManifest.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if manifest.schema_version != 1:
            return None
        if (
            manifest.source_fingerprint != plan.source_fingerprint
            or manifest.plan_fingerprint != plan.plan_fingerprint
            or manifest.kind != plan.kind
            or manifest.n_subsample != plan.n_subsample
            or len(manifest.segments) != len(plan.segments)
        ):
            return None
        dirty = False
        for cached, segment in zip(manifest.segments, plan.segments, strict=False):
            if cached.index != segment.index or abs(cached.start - segment.start) > 1e-6:
                return None
            if not cached.reference_path:
                return None
            ref_path = Path(cached.reference_path)
            if not ref_path.exists() or ref_path.stat().st_size <= 0:
                return None
            # 刷新历史清单中的估算 frame_count，避免片尾片段继续沿用旧值。
            actual_frames = self.ffprobe.count_video_packets(ref_path)
            if actual_frames is not None and actual_frames != cached.frame_count:
                cached.frame_count = actual_frames
                dirty = True
        if dirty:
            try:
                atomic_write_json(path, manifest.model_dump(mode="json"))
            except AvencError:
                pass
        return manifest

    def materialize(
        self,
        plan: SamplePlan,
        input_path: Path,
        input_info: MediaInfo,
        *,
        timeout: float | None = None,
    ) -> SampleManifest:
        existing = self.load_manifest(plan)
        if existing is not None:
            return existing
        primary = input_info.primary_video
        if primary is None:
            raise AvencError("no_video_stream", "输入文件缺少主视频流，无法提取参考样本")
        sample_dir = self.paths.sample_dir(plan.source_fingerprint)
        sample_dir.mkdir(parents=True, exist_ok=True)
        cached_segments: list[CachedSample] = []
        for segment in plan.segments:
            ref_path = sample_dir / f"ref_{plan.kind}_{plan.plan_fingerprint[:12]}_{segment.index:03d}.mkv"
            frame_count: int | None = None
            reference_codec: str | None = None
            # 复用前必须通过完整性校验（可探测、时长/帧数与抽样区间一致），
            # 避免把上次中断留下的截断片段当作无损参考样本。
            validated = self._validate_clip(ref_path, segment.duration, fps_hint=primary.fps)
            if validated is not None:
                frame_count, ref_info = validated
                ref_video = ref_info.primary_video
                reference_codec = reference_codec_label(ref_video.codec_name if ref_video else None)
            if frame_count is None or not ref_path.exists():
                frame_count, reference_codec, _clip_info = self.extract_clip(
                    input_path,
                    primary.index,
                    primary.pix_fmt,
                    segment.start,
                    segment.duration,
                    ref_path,
                    timeout=timeout,
                )
            cached_segments.append(
                CachedSample(
                    index=segment.index,
                    start=segment.start,
                    duration=segment.duration,
                    frame_count=frame_count,
                    reference_path=str(ref_path.resolve()),
                    reference_codec=reference_codec,
                    reason=segment.reason,
                )
            )
        manifest = SampleManifest(
            schema_version=1,
            source_fingerprint=plan.source_fingerprint,
            plan_fingerprint=plan.plan_fingerprint,
            kind=plan.kind,
            segment_duration=plan.segment_duration,
            n_subsample=plan.n_subsample,
            segments=cached_segments,
            created_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
            tool_version=__version__,
        )
        atomic_write_json(self.manifest_path(plan), manifest.model_dump(mode="json"))
        return manifest

    def _validate_clip(
        self,
        clip_path: Path,
        expected_duration: float,
        *,
        fps_hint: float = 0.0,
    ) -> tuple[int, MediaInfo] | None:
        """校验片段完整性：可探测、含视频流、帧数>0 且时长与期望区间一致。

        用于两处：复用已有参考片段前，以及提取到临时文件后、提交为正式参考前。
        """
        if not clip_path.exists() or clip_path.stat().st_size <= 0:
            return None
        try:
            info, packet_count = self.ffprobe.probe_with_packet_count(clip_path)
        except AvencError:
            return None
        video = info.primary_video
        if video is None:
            return None
        # 优先使用实际 packet 计数（片段统一封装为 MKV，一帧一个 packet），
        # 避免容器时长四舍五入导致片尾片段帧数被高估；不可用时再退回元数据估算。
        frame_count = packet_count or video.nb_frames or (
            int(round(info.duration * video.fps)) if video.fps > 0 else 0
        )
        if frame_count <= 0:
            return None
        actual_duration = video.duration if (video.duration and video.duration > 0) else info.duration
        fps = video.fps if video.fps > 0 else fps_hint
        tolerance = max(0.25, (2.0 / fps) if fps > 0 else 0.0)
        if actual_duration <= 0 or abs(actual_duration - expected_duration) > tolerance:
            return None
        return int(frame_count), info

    @staticmethod
    def _cleanup_temp(temp_path: Path) -> None:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass

    def extract_clip(
        self,
        input_path: Path,
        video_index: int,
        pix_fmt: str,
        start: float,
        duration: float,
        ref_path: Path,
        *,
        timeout: float | None,
    ) -> tuple[int, str, MediaInfo]:
        effective_timeout = timeout or self.config.execution.process_timeout_seconds
        stderr_log = ref_path.with_suffix(".extract.log")
        # 先写同目录临时文件，校验完整后原子替换正式参考片段，避免半成品占据缓存路径。
        temp_path = ref_path.with_name(
            f".{ref_path.stem}.{uuid.uuid4().hex[:8]}.part{ref_path.suffix}"
        )
        attempts: list[tuple[str, list[str]]] = []
        cmd_ffv1 = build_reference_extract_command(
            self.ffmpeg,
            input_path=input_path,
            video_stream_index=video_index,
            start=start,
            duration=duration,
            output_path=temp_path,
        )
        attempts.append(("ffv1", cmd_ffv1))
        assert self.ffmpeg.executable is not None
        cmd_x265 = [
            self.ffmpeg.executable,
            *self.ffmpeg.build_base_args(),
            "-y",
            "-ss",
            f"{start:.3f}",
            "-i",
            str(input_path),
            "-t",
            f"{duration:.3f}",
            "-map",
            f"0:{video_index}",
            "-an",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "lossless=1",
            "-pix_fmt",
            pix_fmt,
            str(temp_path),
        ]
        attempts.append(("libx265-lossless", cmd_x265))
        last_result = None
        last_problem = ""
        for label, command in attempts:
            self._cleanup_temp(temp_path)
            result = self.runner.run(
                command,
                timeout=effective_timeout,
                stderr_log_path=stderr_log,
                cancel_event=self.cancel_event,
            )
            last_result = result
            if result.cancelled:
                self._cleanup_temp(temp_path)
                raise AvencError("cancelled", "参考样本提取被取消")
            if result.timed_out:
                self._cleanup_temp(temp_path)
                raise AvencError("process_timeout", f"参考样本提取超时：{ref_path}")
            if not (result.ok and temp_path.exists() and temp_path.stat().st_size > 0):
                last_problem = f"{label} 编码失败（returncode={result.returncode}）"
                continue
            validated = self._validate_clip(temp_path, duration)
            if validated is None:
                last_problem = f"{label} 产物未通过完整性校验（无法探测或时长/帧数异常）"
                continue
            frame_count, ref_info = validated
            ref_video = ref_info.primary_video
            reference_codec = reference_codec_label(ref_video.codec_name if ref_video else None)
            try:
                os.replace(temp_path, ref_path)
            except OSError as exc:
                self._cleanup_temp(temp_path)
                raise AvencError(
                    "ffmpeg_failed",
                    f"无法提交参考样本片段 {ref_path}：{exc}",
                    details={"reference_path": str(ref_path)},
                ) from exc
            return frame_count, reference_codec, ref_info
        self._cleanup_temp(temp_path)
        raise AvencError(
            "ffmpeg_failed",
            f"无法提取参考样本片段 {ref_path.name}（{last_problem or 'FFmpeg 失败'}）",
            details={
                "command": last_result.command if last_result else [],
                "returncode": last_result.returncode if last_result else None,
                "stderr_tail": last_result.stderr_tail[-2000:] if last_result else "",
                "stderr_log_path": str(stderr_log),
                "problem": last_problem,
            },
        )
