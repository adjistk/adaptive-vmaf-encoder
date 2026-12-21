"""候选参数评估（样本编码 + VMAF）与独立验证片段评估。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from avenc.core.cache import (
    CandidateCache,
    build_cache_context,
    cache_key_from_context,
    resolve_vmaf_model_file_hash,
)
from avenc.core.sampler import SampleMaterializer
from avenc.errors import AvencError
from avenc.evaluators.base import VmafRequest
from avenc.evaluators.stats import aggregate_vmaf_results
from avenc.models.encode_config import AppConfig, EncodeConfig
from avenc.models.media_info import MediaInfo
from avenc.models.quality_result import CandidateResult, VmafAggregate
from avenc.models.sampling import SampleManifest, SamplePlan
from avenc.paths import AppPaths
from avenc.services.ffmpeg import FFmpegService
from avenc.services.fingerprint import sha256_text
from avenc.services.output_manager import build_sample_encode_command
from avenc.services.process_runner import ProcessRunner


class CandidateEvaluator:
    """对单个质量参数执行固定搜索样本的编码与 VMAF 评估（带缓存）。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        paths: AppPaths,
        runner: ProcessRunner,
        ffmpeg: FFmpegService,
        ffprobe: Any,
        adapter: Any,
        evaluator: Any,
        task_id: str,
        plan: SamplePlan,
        manifest: SampleManifest,
        input_path: Path,
        input_info: MediaInfo,
        pix_fmt: str,
        input_sha256: str,
        ffmpeg_version: str,
        ffmpeg_configuration_digest: str,
        gpu_model: str | None,
        gpu_driver: str | None,
        vmaf_filter_digest: str,
        platform_type: str = "",
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self.runner = runner
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.adapter = adapter
        self.evaluator = evaluator
        self.task_id = task_id
        self.plan = plan
        self.manifest = manifest
        self.input_path = input_path
        self.input_info = input_info
        self.pix_fmt = pix_fmt
        self.input_sha256 = input_sha256
        self.ffmpeg_version = ffmpeg_version
        self.ffmpeg_configuration_digest = ffmpeg_configuration_digest
        self.gpu_model = gpu_model
        self.gpu_driver = gpu_driver
        self.platform_type = platform_type
        self.vmaf_filter_digest = vmaf_filter_digest
        self.cancel_event = cancel_event
        self.cache = CandidateCache(paths)
        self.warnings: list[str] = []
        # 参考片段在多次候选评估间不变：缓存其探测结果，避免每候选重复 ffprobe
        self._reference_info_cache: dict[str, MediaInfo] = {}

    def _encode_config(self) -> EncodeConfig:
        return EncodeConfig(
            encoder=self.adapter.name,
            pix_fmt=self.pix_fmt,
            source_pix_fmt=self.input_info.primary_video.pix_fmt if self.input_info.primary_video else "",
            bit_depth=self.input_info.primary_video.bit_depth if self.input_info.primary_video else 8,
            output_extension="mkv",
            container_format="matroska",
            video_only=True,
        )

    def _cache_context(self, quality_value: int, video_args: list[str]) -> dict[str, Any]:
        primary = self.input_info.primary_video
        assert primary is not None
        reference_codecs = sorted(
            {sample.reference_codec or "unknown" for sample in self.manifest.segments}
        )
        reference_codec = ",".join(reference_codecs) if reference_codecs else "unknown"
        return build_cache_context(
            input_sha256=self.input_sha256,
            encoder=self.adapter.name,
            quality_value=float(quality_value),
            ffmpeg_version=self.ffmpeg_version,
            ffmpeg_configuration_digest=self.ffmpeg_configuration_digest,
            gpu_model=self.gpu_model,
            gpu_driver=self.gpu_driver,
            platform_type=self.platform_type,
            encoder_args_digest=sha256_text("\x1f".join(video_args)),
            vmaf_model=self.config.vmaf.model,
            vmaf_model_file_hash=resolve_vmaf_model_file_hash(self.config.vmaf.model),
            vmaf_backend=self.evaluator.backend,
            vmaf_filter_digest=self.vmaf_filter_digest,
            sample_plan_fingerprint=self.plan.plan_fingerprint,
            sampling_preprocess={
                "n_subsample": self.plan.n_subsample,
                "segment_duration": self.plan.segment_duration,
                "reference_codec": reference_codec,
                "pts_normalization": "setpts=PTS-STARTPTS on both inputs",
                "allow_pixel_format_conversion": self.config.vmaf.allow_implicit_pixel_depth_conversion,
            },
            pixel_format=self.pix_fmt,
            color_config=primary.color_summary(),
        )

    def _evaluate_constraints(self, aggregate: VmafAggregate) -> tuple[bool, list[str]]:
        """按当前配置的质量约束计算候选是否通过；用于新评估与缓存命中后的重算。"""
        fail_reasons: list[str] = []
        quality = self.config.quality
        if aggregate.mean_vmaf < quality.target_vmaf - 1e-9:
            fail_reasons.append(
                f"mean_vmaf {aggregate.mean_vmaf:.3f} < target_vmaf {quality.target_vmaf}"
            )
        if quality.p5_minimum is not None and aggregate.p5_vmaf < quality.p5_minimum - 1e-9:
            fail_reasons.append(
                f"p5_vmaf {aggregate.p5_vmaf:.3f} < p5_minimum {quality.p5_minimum}"
            )
        return not fail_reasons, fail_reasons

    def evaluate(self, quality_value: int) -> CandidateResult:
        started = time.monotonic()
        encode_cfg = self._encode_config()
        video_args = self.adapter.build_video_args(encode_cfg, quality_value)
        context = self._cache_context(quality_value, video_args)
        cache_key = cache_key_from_context(context)
        if self.config.search.cache_enabled:
            cached = self.cache.load(cache_key, context)
            if cached is not None:
                cached.cached = True
                # 缓存键不包含质量约束阈值；命中后必须按当前配置重算派生结果，
                # 避免沿用旧 target_vmaf / p5_minimum 下的 passed 与 fail_reasons。
                cached.passed, cached.fail_reasons = self._evaluate_constraints(cached.vmaf)
                cached.elapsed_seconds = round(time.monotonic() - started, 3)
                return cached

        primary = self.input_info.primary_video
        assert primary is not None
        label = str(int(quality_value))
        workspace = self.paths.encode_dir(self.task_id) / "search" / f"q_{label}"
        workspace.mkdir(parents=True, exist_ok=True)
        log_dir = self.paths.log_dir(self.task_id)
        log_dir.mkdir(parents=True, exist_ok=True)
        timeout = self.config.execution.process_timeout_seconds

        segment_bytes: list[int] = []
        segment_inputs: list[tuple[int, float, float, Any]] = []
        for seg, ref_sample in zip(self.plan.segments, self.manifest.segments, strict=True):
            seg_output = workspace / f"seg_{seg.index:03d}.mkv"
            if seg_output.exists():
                try:
                    seg_output.unlink()
                except OSError:
                    pass
            command = build_sample_encode_command(
                self.ffmpeg,
                self.adapter,
                input_path=self.input_path,
                video_stream_index=primary.index,
                start=seg.start,
                duration=seg.duration,
                pix_fmt=self.pix_fmt,
                quality_value=quality_value,
                output_path=seg_output,
                container_format="matroska",
            )
            result = self.runner.run(
                command,
                timeout=timeout,
                stderr_log_path=workspace / f"encode_seg_{seg.index:03d}.log",
                cancel_event=self.cancel_event,
            )
            if result.cancelled:
                raise AvencError("cancelled", "候选样本编码被取消")
            if result.timed_out:
                raise AvencError("process_timeout", f"候选 {quality_value} 样本 #{seg.index} 编码超时")
            if not result.ok:
                raise AvencError(
                    "ffmpeg_failed",
                    f"候选 {quality_value} 样本 #{seg.index} 编码失败（returncode={result.returncode}）",
                    details={
                        "command": command,
                        "returncode": result.returncode,
                        "failure_category": result.failure_category,
                        "stderr_tail": result.stderr_tail[-2000:],
                    },
                )
            if not seg_output.exists() or seg_output.stat().st_size <= 0:
                raise AvencError(
                    "output_missing", f"候选 {quality_value} 样本 #{seg.index} 编码后缺少输出文件"
                )
            segment_bytes.append(seg_output.stat().st_size)

            assert ref_sample.reference_path is not None
            ref_info = self._reference_info_cache.get(ref_sample.reference_path)
            if ref_info is None:
                ref_info = self.ffprobe.probe(Path(ref_sample.reference_path))
                self._reference_info_cache[ref_sample.reference_path] = ref_info
            dist_info = self.ffprobe.probe(seg_output)
            vmaf_result = self.evaluator.evaluate(
                VmafRequest(
                    reference_path=ref_sample.reference_path,
                    distorted_path=str(seg_output),
                    log_path=str(workspace / f"vmaf_{seg.index:03d}.json"),
                    model=self.config.vmaf.model,
                    n_subsample=self.plan.n_subsample,
                    threads=self.config.vmaf.threads,
                    timeout=timeout,
                    reference_info=ref_info,
                    distorted_info=dist_info,
                    expected_frame_count=ref_sample.frame_count,
                )
            )
            segment_inputs.append((seg.index, seg.start, seg.duration, vmaf_result))

        aggregate = aggregate_vmaf_results(
            segment_inputs,
            backend=self.evaluator.backend,
            model=self.config.vmaf.model,
            n_subsample=self.plan.n_subsample,
        )
        total_bytes = sum(segment_bytes)
        total_duration = sum(seg.duration for seg in self.plan.segments)
        avg_kbps = (total_bytes * 8.0 / total_duration / 1000.0) if total_duration > 0 else 0.0
        passed, fail_reasons = self._evaluate_constraints(aggregate)
        candidate = CandidateResult(
            quality_value=float(quality_value),
            sample_bytes=total_bytes,
            segment_bytes=segment_bytes,
            total_duration=round(total_duration, 3),
            avg_bitrate_kbps=round(avg_kbps, 3),
            vmaf=aggregate,
            passed=passed,
            fail_reasons=fail_reasons,
            cached=False,
            elapsed_seconds=round(time.monotonic() - started, 3),
            encoder_args_digest=context["encoder_args_digest"],
            sample_plan_fingerprint=self.plan.plan_fingerprint,
        )
        if self.config.search.cache_enabled:
            try:
                self.cache.store(cache_key, context, candidate)
            except AvencError as exc:
                self.warnings.append(f"候选缓存写入失败（不影响本次结果）：{exc.message}")
        return candidate


def evaluate_verification_samples(
    *,
    config: AppConfig,
    paths: AppPaths,
    runner: ProcessRunner,
    ffmpeg: FFmpegService,
    evaluator: Any,
    materializer: SampleMaterializer,
    task_id: str,
    plan: SamplePlan,
    reference_manifest: SampleManifest,
    output_path: Path,
    output_info: MediaInfo,
    workspace_subdir: str,
) -> VmafAggregate:
    """从正式输出提取验证片段（无损 FFV1 容器化），与原始参考样本逐段计算 VMAF。"""
    output_video = output_info.primary_video
    if output_video is None:
        raise AvencError("output_validation_failed", "输出文件缺少主视频流，无法执行独立验证")
    workspace = paths.encode_dir(task_id) / workspace_subdir
    workspace.mkdir(parents=True, exist_ok=True)
    timeout = config.execution.process_timeout_seconds
    segment_inputs: list[tuple[int, float, float, Any]] = []
    for seg, ref_sample in zip(plan.segments, reference_manifest.segments, strict=True):
        assert ref_sample.reference_path is not None
        dist_clip = workspace / f"dist_{plan.kind}_{seg.index:03d}.mkv"
        _frames, _codec, dist_info = materializer.extract_clip(
            output_path,
            output_video.index,
            output_video.pix_fmt,
            seg.start,
            seg.duration,
            dist_clip,
            timeout=timeout,
        )
        ref_info = materializer.ffprobe.probe(Path(ref_sample.reference_path))
        vmaf_result = evaluator.evaluate(
            VmafRequest(
                reference_path=ref_sample.reference_path,
                distorted_path=str(dist_clip),
                log_path=str(workspace / f"vmaf_{plan.kind}_{seg.index:03d}.json"),
                model=config.vmaf.model,
                n_subsample=plan.n_subsample,
                threads=config.vmaf.threads,
                timeout=timeout,
                reference_info=ref_info,
                distorted_info=dist_info,
                expected_frame_count=ref_sample.frame_count,
            )
        )
        segment_inputs.append((seg.index, seg.start, seg.duration, vmaf_result))
    return aggregate_vmaf_results(
        segment_inputs,
        backend=evaluator.backend,
        model=config.vmaf.model,
        n_subsample=plan.n_subsample,
    )
