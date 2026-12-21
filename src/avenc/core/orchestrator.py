"""单任务编排器：探测、抽样、搜索、正式编码、原子提交、独立验证、扩大抽样、恢复与报告。"""

from __future__ import annotations

import os
import subprocess
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from avenc import __version__
from avenc.acceleration.capability_detector import (
    Diagnostics,
    resolve_default_vmaf_backend,
    run_capability_detection,
)
from avenc.core.cq_search import BoundedQualitySearch
from avenc.core.probe import preflight_input, probe_media
from avenc.core.quality_evaluator import CandidateEvaluator
from avenc.core.reports import write_task_reports
from avenc.core.sampler import (
    SampleMaterializer,
    plan_expanded_samples,
    plan_search_samples,
    plan_verification_samples,
)
from avenc.core.verifier import (
    anomaly_starts_from,
    merge_anomalies,
    needs_expansion,
    run_verification_stage,
)
from avenc.encoders.base import BaseEncoderAdapter, encode_adapter_factory
from avenc.errors import ERROR_REGISTRY, AvencError, EncoderError, OutputError, TaskError
from avenc.evaluators.base import VmafRequest
from avenc.evaluators.libvmaf_cpu import LibVmafCpuEvaluator
from avenc.evaluators.libvmaf_cuda import LibVmafCudaEvaluator
from avenc.models.encode_config import AppConfig, EncodeConfig
from avenc.models.environment import RuntimeEnvironment
from avenc.models.media_info import MediaInfo
from avenc.models.quality_result import (
    SearchResult,
    SearchStatus,
    VerificationResult,
)
from avenc.models.sampling import SamplePlan
from avenc.models.task import (
    ACTIVE_STATUSES,
    ErrorDetail,
    ProcessHandle,
    TaskRecord,
    TaskStatus,
    apply_transition,
    can_transition,
    utc_now,
)
from avenc.paths import AppPaths
from avenc.services.event_logger import EventLogError, EventLogger
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.file_lock import (
    FileLock,
    LockTimeoutError,
    TaskAlreadyRunningError,
    gpu_lock_path,
    io_lock_path,
    read_lock_metadata,
    task_lock_path,
)
from avenc.services.fingerprint import canonical_digest, sha256_file, sha256_text
from avenc.services.json_store import TaskStore
from avenc.services.output_manager import (
    backup_output_path,
    build_full_encode_command,
    build_sample_encode_command,
    check_disk_space,
    commit_output,
    infer_container,
    isolate_temp_file,
    resolve_output_path,
    restore_backup_output,
    run_decode_checks,
    temp_output_path,
    validate_output_info,
)
from avenc.services.process_runner import ProcessRunner, parse_ffmpeg_time_us

RESUMABLE_STATUSES = frozenset(
    {TaskStatus.INTERRUPTED, TaskStatus.CANCELLED, *ACTIVE_STATUSES}
)


@dataclass
class EncodeOptions:
    encoder: str | None = None
    vmaf_backend: str = "auto"
    overwrite: bool | None = None
    allow_best_effort: bool | None = None
    output: Path | None = None
    output_dir: Path | None = None


@dataclass
class RuntimeBundle:
    adapter: BaseEncoderAdapter
    backend: str
    evaluator: Any
    capabilities: Any
    vmaf_filter_digest: str


@dataclass
class ProgressInfo:
    stage: str
    out_time_seconds: float | None = None
    percent: float | None = None
    speed: str = ""
    frame: str = ""


def exit_code_for_task(record: TaskRecord) -> int:
    if record.status in (TaskStatus.COMPLETED, TaskStatus.COMPLETED_WITH_WARNINGS):
        return 0
    if record.status == TaskStatus.QUALITY_TARGET_UNREACHABLE:
        return 6
    if record.status == TaskStatus.SEARCH_UNSTABLE:
        return 7
    if record.status == TaskStatus.INTERRUPTED:
        return 8
    if record.status == TaskStatus.CANCELLED:
        return 1
    if record.error is not None:
        info = ERROR_REGISTRY.get(record.error.code)
        if info is not None:
            return info.exit_code
    return 1


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def final_verification_passed(
    verification: VerificationResult | None,
    expanded: VerificationResult | None,
) -> bool:
    """保守口径：独立验证不通过即不通过；扩大抽样只用于确认/定位异常，不能把失败改判为通过。"""
    if verification is None or not verification.passed:
        return False
    if expanded is not None and not expanded.passed:
        return False
    return True


class _GpuSlotLease:
    """GPU 槽位租约：device 门锁（独占/共享）+ 可选槽位锁，按逆序统一释放。"""

    def __init__(self, locks: list[FileLock], device_index: int, slot: int) -> None:
        self.locks = locks
        self.device_index = device_index
        self.slot = slot
        self._released = False

    @property
    def acquired(self) -> bool:
        return not self._released and all(lock.acquired for lock in self.locks)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        for lock in reversed(self.locks):
            lock.release()


class TaskOrchestrator:
    """管理单个 / 批量任务的完整生命周期。"""

    def __init__(
        self,
        config: AppConfig,
        paths: AppPaths,
        *,
        runner: ProcessRunner | None = None,
        ffmpeg: FFmpegService | None = None,
        ffprobe: FFprobeService | None = None,
        diagnostics: Diagnostics | None = None,
        event_logger: EventLogger | None = None,
        progress_callback: Callable[[ProgressInfo], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.paths = paths
        paths.ensure()
        self.event_logger = event_logger or EventLogger(paths.events_dir)
        self.runner = runner or ProcessRunner(default_timeout=config.execution.process_timeout_seconds)
        self.ffmpeg = ffmpeg or FFmpegService(self.runner)
        self.ffprobe = ffprobe or FFprobeService(self.runner)
        self._diagnostics = diagnostics
        self.store = TaskStore(paths.tasks_dir)
        self.progress_callback = progress_callback
        self.cancel_event = cancel_event or threading.Event()
        self.interrupt_event = threading.Event()
        # 让 FFmpeg / FFprobe 查询类调用也能被统一取消（关键子进程调用另行显式传入）
        self.ffmpeg.cancel_event = self.cancel_event
        self.ffprobe.cancel_event = self.cancel_event
        self._compat_preflight_cache: dict[tuple[Any, ...], str | None] = {}

    def request_interrupt(self) -> None:
        """标记用户中断并触发所有阶段（含子进程）取消。"""
        self.interrupt_event.set()
        self.cancel_event.set()

    # ------------------------------------------------------------------
    # 环境 / 能力
    # ------------------------------------------------------------------
    def diagnostics(self) -> Diagnostics:
        if self._diagnostics is None:
            self._diagnostics = run_capability_detection(
                self.config,
                runner=self.runner,
                ffmpeg_service=self.ffmpeg,
                ffprobe_service=self.ffprobe,
            )
        return self._diagnostics

    def environment(self) -> RuntimeEnvironment:
        return self.diagnostics().environment

    def _task_config(self, record: TaskRecord) -> AppConfig:
        if record.config_snapshot:
            return AppConfig.model_validate(record.config_snapshot)
        return self.config

    # ------------------------------------------------------------------
    # 编码器 / VMAF 后端解析（不静默切换）
    # ------------------------------------------------------------------
    def _platform_encoders(self, env: RuntimeEnvironment, cfg: AppConfig) -> list[str]:
        if env.platform_type == "windows_nvidia":
            if not cfg.nvidia.enabled:
                raise EncoderError(
                    "encoder_not_configured",
                    "Windows NVIDIA 编码未启用（nvidia.enabled=false）",
                )
            return ["hevc_nvenc", "av1_nvenc"]
        if env.platform_type == "macos_apple_silicon":
            if not cfg.apple_silicon.enabled:
                raise EncoderError(
                    "encoder_not_configured",
                    "macOS Apple Silicon 编码未启用（apple_silicon.enabled=false）",
                )
            return ["hevc_videotoolbox"]
        if not env.supported_platform:
            raise EncoderError(
                "unsupported_platform",
                f"不支持的平台：{env.platform_type}；第一版仅正式支持 Windows NVIDIA 与 macOS Apple Silicon ARM64",
            )
        return []

    def resolve_encoder(self, cfg: AppConfig, env: RuntimeEnvironment, requested: str | None) -> str:
        allowed = self._platform_encoders(env, cfg)
        if requested is None:
            return allowed[0]
        if requested in allowed:
            return requested
        if requested in {"hevc_nvenc", "av1_nvenc", "hevc_videotoolbox"}:
            raise EncoderError(
                "unsupported_encoder_quality_combo",
                f"编码器 {requested} 不适用于当前平台 {env.platform_type}（可用：{', '.join(allowed)}）",
                details={"requested": requested, "allowed": allowed},
            )
        raise EncoderError(
            "encoder_unsupported",
            f"不支持的编码器：{requested}（可用：{', '.join(allowed)}）",
            details={"requested": requested, "allowed": allowed},
        )

    def _resolve_backend(self, cfg: AppConfig, env: RuntimeEnvironment, requested: str | None) -> str:
        value = (requested or "auto").lower()
        if value not in {"auto", "cuda", "cpu"}:
            raise AvencError(
                "vmaf_backend_invalid",
                f"无效的 VMAF 后端：{requested}（只能是 auto / cuda / cpu）",
            )
        resolved = resolve_default_vmaf_backend(cfg, env) if value == "auto" else value
        if value == "cpu" and env.is_windows and not cfg.vmaf.allow_explicit_cpu_on_windows:
            raise AvencError(
                "vmaf_backend_not_allowed",
                "Windows 上显式使用 CPU VMAF 需要配置 vmaf.allow_explicit_cpu_on_windows=true",
                details={"requested": requested},
            )
        if resolved == "cuda":
            if not env.is_windows:
                raise AvencError(
                    "vmaf_cuda_unavailable",
                    "CUDA VMAF 后端仅在 Windows NVIDIA 平台支持；当前平台请使用 cpu 后端",
                    details={"requested": requested, "platform": env.platform_type},
                )
            if not cfg.nvidia.acceleration.libvmaf_cuda:
                raise AvencError(
                    "vmaf_backend_not_allowed",
                    "nvidia.acceleration.libvmaf_cuda=false 已禁用 CUDA VMAF；"
                    "请显式指定 --vmaf-backend cpu（需配置允许）或启用 nvidia.acceleration.libvmaf_cuda",
                    details={"requested": requested, "resolved": resolved},
                )
        return resolved

    def _build_evaluator(self, backend: str, cfg: AppConfig, env: RuntimeEnvironment) -> Any:
        timeout = cfg.execution.process_timeout_seconds
        if backend == "cpu":
            return LibVmafCpuEvaluator(
                self.runner,
                self.ffmpeg,
                self.ffprobe,
                allow_pixel_format_conversion=cfg.vmaf.allow_implicit_pixel_depth_conversion,
                threads=cfg.vmaf.threads,
                timeout=timeout,
                try_videotoolbox_decode=bool(
                    env.is_macos and cfg.apple_silicon.acceleration.videotoolbox_decode is not False
                ),
                cancel_event=self.cancel_event,
            )
        if backend == "cuda":
            return LibVmafCudaEvaluator(
                self.runner,
                self.ffmpeg,
                self.ffprobe,
                allow_pixel_format_conversion=cfg.vmaf.allow_implicit_pixel_depth_conversion,
                threads=cfg.vmaf.threads,
                timeout=timeout,
                cancel_event=self.cancel_event,
                use_nvdec=cfg.nvidia.acceleration.nvdec,
                use_scale_cuda=cfg.nvidia.acceleration.scale_cuda,
                scale_npp=cfg.nvidia.acceleration.scale_npp,
            )
        raise AvencError("vmaf_backend_invalid", f"无效的 VMAF 后端：{backend}")

    def prepare_runtime(self, record: TaskRecord, cfg: AppConfig) -> RuntimeBundle:
        """解析编码器、VMAF 后端与评估器，并校验真实能力（可用性来自诊断 smoke test）。"""
        diag = self.diagnostics()
        env = diag.environment
        backend = self._resolve_backend(cfg, env, record.options.get("vmaf_backend", "auto"))
        eval_caps = diag.evaluators.get(backend)
        if eval_caps is None or not eval_caps.available:
            code = eval_caps.code if eval_caps and eval_caps.code else (
                "vmaf_cuda_unavailable" if backend == "cuda" else "vmaf_cpu_unavailable"
            )
            reason = eval_caps.reason if eval_caps else "未检测"
            hint = None
            if backend == "cuda" and env.is_windows and cfg.vmaf.allow_explicit_cpu_on_windows and (
                diag.evaluators.get("cpu") and diag.evaluators["cpu"].available
            ):
                hint = (
                    "CUDA VMAF 后端不可用且不会静默回退；如确认知情，可显式使用 --vmaf-backend cpu。"
                )
            raise AvencError(code, f"VMAF 后端 {backend} 不可用：{reason}", hint=hint)
        enc_caps = diag.encoders.get(record.encoder)
        if enc_caps is None or not enc_caps.available:
            code = enc_caps.code if enc_caps and enc_caps.code else "encoder_unavailable"
            reason = enc_caps.reason if enc_caps else "未检测该编码器"
            raise AvencError(code, f"编码器 {record.encoder} 不可用：{reason}")
        if record.encoder in {"hevc_nvenc", "av1_nvenc"} and len(env.gpus) > 1:
            raise EncoderError(
                "environment_check_failed",
                f"检测到 {len(env.gpus)} 张 NVIDIA GPU；第一版仅支持单 GPU 环境，"
                "GPU 锁与实际编码/CUDA 评估设备可能不一致，请显式屏蔽多余 GPU 后重试",
                details={"gpu_count": len(env.gpus), "gpus": [gpu.name for gpu in env.gpus]},
            )
        adapter = encode_adapter_factory(record.encoder, cfg, self.ffmpeg)
        adapter._help = self.ffmpeg.encoder_help(record.encoder)  # noqa: SLF001
        evaluator = self._build_evaluator(backend, cfg, env)
        filter_digest_payload: dict[str, Any] = {
            "backend": backend,
            "filter_name": evaluator.filter_name,
            "supported_pixel_formats": list(evaluator.supported_pixel_formats),
            "model": cfg.vmaf.model,
            "log_format": cfg.vmaf.log_format,
            "allow_implicit_pixel_depth_conversion": cfg.vmaf.allow_implicit_pixel_depth_conversion,
            "threads": cfg.vmaf.threads,
        }
        if backend == "cuda":
            filter_digest_payload.update(
                {
                    "nvdec": cfg.nvidia.acceleration.nvdec,
                    "scale_cuda": cfg.nvidia.acceleration.scale_cuda,
                    "scale_npp": cfg.nvidia.acceleration.scale_npp,
                    "scale_filter": getattr(evaluator, "_scale_filter", None)
                    or evaluator._resolve_scale_filter(),  # noqa: SLF001
                }
            )
        filter_digest = sha256_text(canonical_digest(filter_digest_payload))
        return RuntimeBundle(
            adapter=adapter,
            backend=backend,
            evaluator=evaluator,
            capabilities=enc_caps,
            vmaf_filter_digest=filter_digest,
        )

    # ------------------------------------------------------------------
    # 事件与持久化辅助
    # ------------------------------------------------------------------
    def _emit(self, record: TaskRecord | None, event: str, **fields: Any) -> None:
        try:
            self.event_logger.log(event, task_id=record.task_id if record else None, **fields)
        except EventLogError as exc:
            message = f"事件日志写入失败（{event}）：{exc.message}"
            if record is not None and message not in record.warnings:
                record.warnings.append(message)
            self._warn(message)

    def _warn(self, message: str) -> None:
        if self.progress_callback is not None:
            try:
                self.progress_callback(ProgressInfo(stage="warning", speed=message))
            except Exception:
                pass

    def _save(self, record: TaskRecord) -> None:
        record.updated_at = utc_now()
        self.store.save(record)

    def _go(self, record: TaskRecord, target: TaskStatus, reason: str = "") -> None:
        if record.status != target:
            apply_transition(record, target, phase=target.value, reason=reason)
        else:
            record.phase = target.value
            record.updated_at = utc_now()
        self._save(record)
        self._emit(record, "status_changed", status=record.status.value, reason=reason)

    def _mark_phase(self, record: TaskRecord, phase: str) -> None:
        if phase not in record.completed_phases:
            record.completed_phases.append(phase)
        self._save(record)

    # ------------------------------------------------------------------
    # 任务创建 / dry-run / 恢复入口
    # ------------------------------------------------------------------
    def build_task_record(
        self,
        input_path: Path,
        options: EncodeOptions,
    ) -> TaskRecord:
        cfg = self.config
        diag = self.diagnostics()
        env = diag.environment
        if not env.ffmpeg_available or not env.ffprobe_available:
            raise AvencError(
                "environment_check_failed",
                "FFmpeg / FFprobe 不可用，请先运行 avenc doctor 检查环境",
            )
        input_path = input_path.resolve()
        encoder = self.resolve_encoder(cfg, env, options.encoder)
        overwrite = cfg.execution.overwrite if options.overwrite is None else options.overwrite
        allow_best_effort = (
            cfg.search.allow_best_effort
            if options.allow_best_effort is None
            else options.allow_best_effort
        )
        final_path = resolve_output_path(
            input_path,
            output=options.output,
            output_dir=options.output_dir,
            overwrite=overwrite,
        )
        task_id = f"t_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        record = TaskRecord(
            task_id=task_id,
            status=TaskStatus.QUEUED,
            input_path=str(input_path),
            output_path=str(final_path),
            encoder=encoder,
            config_snapshot=cfg.model_dump(mode="json"),
            config_hash=cfg.config_hash(),
            options={
                "encoder": encoder,
                "vmaf_backend": options.vmaf_backend,
                "overwrite": overwrite,
                "allow_best_effort": allow_best_effort,
            },
            ffmpeg_version=env.ffmpeg_version,
            gpu_info=env.gpu_digest(),
        )
        self._save(record)
        self._emit(record, "task_created", input=record.input_path, output=record.output_path, encoder=encoder)
        return record

    def encode_file(
        self,
        input_path: Path,
        options: EncodeOptions | None = None,
    ) -> TaskRecord:
        options = options or EncodeOptions()
        record = self.build_task_record(input_path, options)
        return self.run_record(record, resume=False)

    def run_record(self, record: TaskRecord, *, resume: bool = False) -> TaskRecord:
        cfg = self._task_config(record)
        task_lock = FileLock(
            task_lock_path(self.paths.locks_dir, record.task_id),
            timeout=0.0,
            metadata={"task_id": record.task_id, "purpose": "task"},
        )
        if not task_lock.try_acquire():
            meta = self._read_meta(task_lock.path) or {}
            raise TaskAlreadyRunningError(record.task_id, metadata=meta)
        gpu_lock: _GpuSlotLease | None = None
        io_locks: list[FileLock] = []
        started = time.monotonic()
        try:
            gpu_lock = self._acquire_gpu_slot(record)
            # 输入/输出路径锁从流水线开始即持有：防止同一输入输出任务并行重复启动
            io_lock = FileLock(
                io_lock_path(self.paths.locks_dir, Path(record.input_path), Path(record.output_path)),
                timeout=10.0,
                metadata={"task_id": record.task_id, "purpose": "io"},
            )
            try:
                io_lock.acquire()
            except AvencError as exc:
                raise AvencError(
                    "lock_timeout",
                    f"无法获取输入/输出路径锁：{record.output_path}（可能另一任务正在执行同一输入输出任务）",
                    details=exc.details,
                ) from exc
            io_locks.append(io_lock)
            self._run_pipeline(record, cfg, resume=resume)
            return record
        finally:
            record.process = None
            record.elapsed_seconds = round(
                float(record.stats.get("elapsed_before_seconds", 0.0)) + (time.monotonic() - started), 3
            )
            try:
                self._save(record)
            except AvencError:
                pass
            for lock in io_locks:
                lock.release()
            if gpu_lock is not None:
                gpu_lock.release()
            task_lock.release()

    @staticmethod
    def _read_meta(path: Path) -> dict[str, Any] | None:
        from avenc.services.file_lock import read_lock_metadata

        return read_lock_metadata(path)

    def _acquire_gpu_slot(self, record: TaskRecord) -> _GpuSlotLease | None:
        if record.encoder not in {"hevc_nvenc", "av1_nvenc"}:
            return None
        env = self.environment()
        device_index = env.primary_gpu.index if env.primary_gpu else 0
        execution = self._task_config(record).execution
        slots = max(1, execution.gpu_tasks_per_device)
        timeout = execution.gpu_lock_timeout_seconds
        deadline = time.monotonic() + timeout
        gate_path = gpu_lock_path(self.paths.locks_dir, device_index)
        # 设备级门锁：单槽位模式独占（阻止所有其他任务）；多槽位模式共享（允许多个多槽位任务，
        # 但阻塞单槽位任务）。这样不同 gpu_tasks_per_device 配置之间也能正确互斥。
        gate = FileLock(
            gate_path,
            timeout=0.0,
            metadata={
                "task_id": record.task_id,
                "purpose": f"gpu:{device_index}",
                "mode": "exclusive" if slots == 1 else "shared",
            },
            shared=slots > 1,
        )
        while not gate.try_acquire():
            if self.cancel_event.is_set():
                raise AvencError("interrupted", "等待 GPU 设备锁时被中断")
            if time.monotonic() >= deadline:
                raise LockTimeoutError(gate_path, read_lock_metadata(gate_path))
            time.sleep(0.1)
        if slots == 1:
            self._emit(record, "gpu_lock_acquired", device=device_index, slot=0)
            return _GpuSlotLease([gate], device_index, 0)
        while True:
            for slot in range(slots):
                slot_lock = FileLock(
                    gate_path.with_name(f"gpu_{device_index}_slot_{slot}.lock"),
                    timeout=0.0,
                    metadata={
                        "task_id": record.task_id,
                        "purpose": f"gpu:{device_index}",
                        "slot": slot,
                    },
                )
                if slot_lock.try_acquire():
                    self._emit(record, "gpu_lock_acquired", device=device_index, slot=slot)
                    return _GpuSlotLease([gate, slot_lock], device_index, slot)
            if self.cancel_event.is_set():
                gate.release()
                raise AvencError("interrupted", "等待 GPU 设备锁时被中断")
            if time.monotonic() >= deadline:
                gate.release()
                slot0_path = gate_path.with_name(f"gpu_{device_index}_slot_0.lock")
                raise LockTimeoutError(slot0_path, read_lock_metadata(slot0_path))
            time.sleep(0.1)

    def _run_compat_preflight(
        self,
        record: TaskRecord,
        cfg: AppConfig,
        runtime: RuntimeBundle,
        info: MediaInfo,
        final_path: Path,
    ) -> None:
        """在搜索前用实际像素格式 + 目标容器/tag 做一次短片段兼容性预检。

        避免 VideoToolbox 的 hvc1/10-bit、NVENC 的像素格式映射等只在正式编码阶段才暴露失败；
        同一进程内按（编码器、像素格式、容器、编码参数）缓存结果。
        """
        primary = info.primary_video
        if primary is None:
            return
        adapter = runtime.adapter
        pix_fmt = adapter.map_pixel_format(primary.pix_fmt, runtime.capabilities.pixel_formats or None)
        container = infer_container(final_path)
        encode_cfg = EncodeConfig(
            encoder=adapter.name,
            pix_fmt=pix_fmt,
            source_pix_fmt=primary.pix_fmt,
            bit_depth=primary.bit_depth,
            output_extension=container.extension,
            container_format=container.muxer,
            video_only=True,
        )
        quality0 = adapter.get_search_bounds().initial_value
        video_args = adapter.build_video_args(encode_cfg, quality0)
        cache_key = (
            adapter.name,
            pix_fmt,
            container.extension,
            container.muxer,
            tuple(video_args),
        )
        cache = self._compat_preflight_cache
        if cache_key in cache:
            cached_problem = cache[cache_key]
            if cached_problem:
                raise EncoderError(
                    "encoder_preflight_failed",
                    f"{adapter.name} 目标格式兼容性预检失败（缓存结果）：{cached_problem}",
                    details={"encoder": adapter.name, "pix_fmt": pix_fmt, "container": container.extension},
                )
            return
        workspace = self.paths.encode_dir(record.task_id) / "preflight"
        workspace.mkdir(parents=True, exist_ok=True)
        output = workspace / f"compat_{adapter.name}{('.' + container.extension) if container.extension else '.mkv'}"
        try:
            output.unlink(missing_ok=True)
        except OSError:
            pass
        command = [
            self.ffmpeg.executable or "ffmpeg",
            *self.ffmpeg.build_base_args(),
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30:duration=1",
            "-an",
            "-sn",
            "-dn",
            *video_args,
            "-frames:v",
            "30",
            str(output),
        ]
        timeout = cfg.execution.process_timeout_seconds or 90.0
        result = self.runner.run(command, timeout=timeout, cancel_event=self.cancel_event)
        if result.cancelled:
            raise AvencError("cancelled", "编码器兼容性预检被取消")
        problem: str | None = None
        if not result.ok:
            problem = (
                f"短片段编码失败（returncode={result.returncode}）："
                f"{result.stderr_tail[-600:].strip() or '无 stderr'}"
            )
        elif not output.exists() or output.stat().st_size <= 0:
            problem = "短片段编码未生成有效输出文件"
        if problem is not None:
            cache[cache_key] = problem
            raise EncoderError(
                "encoder_preflight_failed",
                f"{adapter.name} 目标格式兼容性预检失败（pix_fmt={pix_fmt}, container={container.extension}）：{problem}",
                details={
                    "encoder": adapter.name,
                    "pix_fmt": pix_fmt,
                    "container": container.extension,
                    "muxer": container.muxer,
                    "command": command,
                    "returncode": result.returncode,
                    "stderr_tail": result.stderr_tail[-2000:],
                },
            )
        cache[cache_key] = None
        payload = {
            "encoder": adapter.name,
            "pix_fmt": pix_fmt,
            "container": container.extension,
            "muxer": container.muxer,
            "ok": True,
        }
        record.stats["encoder_preflight"] = payload
        self._emit(record, "encoder_preflight_passed", **payload)

    # ------------------------------------------------------------------
    # 核心流水线
    # ------------------------------------------------------------------
    def _run_pipeline(
        self,
        record: TaskRecord,
        cfg: AppConfig,
        *,
        resume: bool,
    ) -> None:
        record.attempts += 1
        record.stats.setdefault("elapsed_before_seconds", 0.0)
        record.error = None
        self._save(record)
        if resume:
            self._emit(record, "task_resume", status=record.status.value, completed_phases=list(record.completed_phases))
        runtime: RuntimeBundle | None = None
        info: MediaInfo | None = None
        input_path = Path(record.input_path)
        final_path = Path(record.output_path)
        try:
            if resume:
                self._recover_pending(record, cfg)
                info = self._load_or_probe_for_resume(record, cfg)
            # ---------------- 探测 ----------------
            if "probed" not in record.completed_phases:
                self._go(record, TaskStatus.PROBING, "probe input")
                info = self._phase_probe(record, cfg, input_path, resume=resume)
                self._mark_phase(record, "probed")
            if info is None:
                info = MediaInfo.model_validate(record.input_info)
            # ---------------- 抽样 ----------------
            if "sampled" not in record.completed_phases:
                self._go(record, TaskStatus.SAMPLING, "materialize reference samples")
                self._phase_sampling(record, cfg, info, input_path)
                self._mark_phase(record, "sampled")
            plan, manifest = self._load_sample_plan(record)
            materializer = SampleMaterializer(
                cfg,
                self.paths,
                self.runner,
                self.ffmpeg,
                self.ffprobe,
                cancel_event=self.cancel_event,
            )
            # ---------------- 搜索 ----------------
            if "searched" not in record.completed_phases:
                self._go(record, TaskStatus.SEARCHING, "quality search")
                runtime = self.prepare_runtime(record, cfg)
                record.vmaf_backend = runtime.backend
                record.encoder_quality_param = runtime.adapter.quality_param_name
                self._save(record)
                self._run_compat_preflight(record, cfg, runtime, info, final_path)
                outcome = self._phase_search(record, cfg, info, input_path, plan, manifest, runtime, materializer)
                if outcome is not None:
                    return
            if record.selected_quality is None:
                raise TaskError("task_state_invalid", "任务缺少 selected_quality，无法进入正式编码")
            # ---------------- 正式编码 ----------------
            if "encoded" not in record.completed_phases:
                if runtime is None:
                    runtime = self.prepare_runtime(record, cfg)
                    record.vmaf_backend = runtime.backend
                    record.encoder_quality_param = runtime.adapter.quality_param_name
                self._go(record, TaskStatus.ENCODING, "full encode + output validation")
                self._phase_encode(record, cfg, info, input_path, final_path, runtime)
                self._mark_phase(record, "encoded")
            # ---------------- 独立验证 / 扩大抽样 ----------------
            if runtime is None:
                runtime = self.prepare_runtime(record, cfg)
            final_path = Path(record.output_path)
            self._phase_verify(record, cfg, info, input_path, final_path, runtime, materializer)
        except KeyboardInterrupt:
            self._handle_failure(record, cfg, AvencError("interrupted", "任务被用户中断（Ctrl+C）"))
        except AvencError as exc:
            self._handle_failure(record, cfg, exc)
        except Exception as exc:  # noqa: BLE001 - 兜底未预期异常，避免任务停留在活跃状态且无报告
            self._handle_unexpected_exception(record, cfg, exc)

    def _load_or_probe_for_resume(self, record: TaskRecord, cfg: AppConfig) -> MediaInfo | None:
        if record.input_info:
            try:
                return MediaInfo.model_validate(record.input_info)
            except Exception:
                return None
        return None

    # ------------------------------------------------------------------
    # 各阶段实现
    # ------------------------------------------------------------------
    def _phase_probe(self, record: TaskRecord, cfg: AppConfig, input_path: Path, *, resume: bool) -> MediaInfo:
        if not input_path.exists():
            raise AvencError("input_missing", f"输入文件不存在：{input_path}")
        self._emit(record, "phase_started", phase="probing", input=str(input_path))
        digest = sha256_file(input_path)
        if record.input_fingerprint and record.input_fingerprint != digest:
            raise TaskError(
                "task_state_invalid",
                "输入文件内容指纹与任务记录不一致，拒绝在已变化的数据上恢复任务",
                details={
                    "expected": record.input_fingerprint,
                    "actual": digest,
                    "task_id": record.task_id,
                },
            )
        record.input_fingerprint = digest
        info = probe_media(self.ffprobe, input_path)
        warnings = preflight_input(info, cfg)
        record.input_info = info.model_dump(mode="json")
        record.warnings = _dedupe(record.warnings + warnings)
        self._save(record)
        primary = info.primary_video
        self._emit(
            record,
            "media_probed",
            duration=info.duration,
            container=info.format_name,
            video_codec=primary.codec_name if primary else None,
            width=primary.width if primary else None,
            height=primary.height if primary else None,
            pix_fmt=primary.pix_fmt if primary else None,
            fps=primary.fps if primary else None,
            hdr=info.is_hdr,
            dolby_vision=info.has_dolby_vision,
            input_fingerprint=digest,
        )
        return info

    def _phase_sampling(
        self, record: TaskRecord, cfg: AppConfig, info: MediaInfo, input_path: Path
    ) -> None:
        assert record.input_fingerprint is not None
        self._emit(record, "phase_started", phase="sampling")
        plan = plan_search_samples(info.duration, record.input_fingerprint, cfg)
        materializer = SampleMaterializer(
            cfg,
            self.paths,
            self.runner,
            self.ffmpeg,
            self.ffprobe,
            cancel_event=self.cancel_event,
        )
        manifest = materializer.materialize(
            plan, input_path, info, timeout=cfg.execution.process_timeout_seconds
        )
        record.sample_plan = {
            "plan": plan.model_dump(mode="json"),
            "manifest": manifest.model_dump(mode="json"),
        }
        self._save(record)
        self._emit(
            record,
            "sampling_plan_created",
            plan_fingerprint=plan.plan_fingerprint,
            segment_count=len(plan.segments),
            segments=[{"start": s.start, "duration": s.duration} for s in plan.segments],
        )
        self._emit(record, "phase_completed", phase="sampling")

    def _load_sample_plan(self, record: TaskRecord) -> tuple[SamplePlan, Any]:
        assert record.sample_plan is not None
        plan = SamplePlan.model_validate(record.sample_plan["plan"])
        from avenc.models.sampling import SampleManifest

        manifest = SampleManifest.model_validate(record.sample_plan["manifest"])
        return plan, manifest

    def _phase_search(
        self,
        record: TaskRecord,
        cfg: AppConfig,
        info: MediaInfo,
        input_path: Path,
        plan: SamplePlan,
        manifest: Any,
        runtime: RuntimeBundle,
        materializer: SampleMaterializer,
    ) -> TaskRecord | None:
        self._emit(record, "phase_started", phase="searching", encoder=record.encoder, vmaf_backend=runtime.backend)
        primary = info.primary_video
        assert primary is not None
        caps = runtime.capabilities
        pix_fmt = runtime.adapter.map_pixel_format(primary.pix_fmt, caps.pixel_formats or None)
        record.pix_fmt = pix_fmt
        self._save(record)
        env = self.environment()
        gpu = env.primary_gpu
        candidate_evaluator = CandidateEvaluator(
            config=cfg,
            paths=self.paths,
            runner=self.runner,
            ffmpeg=self.ffmpeg,
            ffprobe=self.ffprobe,
            adapter=runtime.adapter,
            evaluator=runtime.evaluator,
            task_id=record.task_id,
            plan=plan,
            manifest=manifest,
            input_path=input_path,
            input_info=info,
            pix_fmt=pix_fmt,
            input_sha256=record.input_fingerprint or "",
            ffmpeg_version=env.ffmpeg_version,
            ffmpeg_configuration_digest=env.ffmpeg_configuration_digest,
            gpu_model=gpu.name if gpu else None,
            gpu_driver=gpu.driver_version if gpu else None,
            platform_type=env.platform_type,
            vmaf_filter_digest=runtime.vmaf_filter_digest,
            cancel_event=self.cancel_event,
        )
        search = BoundedQualitySearch(
            runtime.adapter,
            cfg,
            candidate_evaluator.evaluate,
            vmaf_backend=runtime.backend,
            sample_plan_fingerprint=plan.plan_fingerprint,
        ).run()
        if candidate_evaluator.warnings:
            record.warnings = _dedupe(record.warnings + candidate_evaluator.warnings)
        record.search_result = search.model_dump(mode="json")
        self._save(record)
        self._emit(
            record,
            "search_completed",
            status=search.status.value,
            attempts=search.attempts,
            candidates=[
                {
                    "quality": c.quality_value,
                    "mean_vmaf": round(c.vmaf.mean_vmaf, 3),
                    "p5_vmaf": round(c.vmaf.p5_vmaf, 3),
                    "sample_bytes": c.sample_bytes,
                    "passed": c.passed,
                    "cached": c.cached,
                }
                for c in search.candidates
            ],
        )
        if search.status == SearchStatus.FOUND and search.selected is not None:
            record.selected_quality = float(search.selected.quality_value)
            self._mark_phase(record, "searched")
            self._emit(
                record,
                "quality_selected",
                quality_parameter=runtime.adapter.quality_param_name,
                quality_value=record.selected_quality,
                mean_vmaf=round(search.selected.vmaf.mean_vmaf, 3),
                p5_vmaf=round(search.selected.vmaf.p5_vmaf, 3),
                sample_bytes=search.selected.sample_bytes,
            )
            return None
        if search.status == SearchStatus.QUALITY_TARGET_UNREACHABLE:
            allow_best_effort = bool(record.options.get("allow_best_effort", cfg.search.allow_best_effort))
            if allow_best_effort and search.best_quality is not None:
                record.selected_quality = float(search.best_quality.quality_value)
                record.stats["degraded_best_effort"] = True
                record.stats["satisfiable"] = False
                note = (
                    "降级模式（satisfiable=false）：编码器搜索边界内没有候选满足质量约束，"
                    f"按 allow_best_effort 使用质量最好的已测候选 {record.selected_quality:g}"
                    f"（Mean VMAF={search.best_quality.vmaf.mean_vmaf:.3f}）。"
                )
                record.warnings = _dedupe(record.warnings + [note])
                self._mark_phase(record, "searched")
                self._emit(
                    record,
                    "quality_selected_best_effort",
                    quality_value=record.selected_quality,
                    mean_vmaf=round(search.best_quality.vmaf.mean_vmaf, 3),
                    satisfiable=False,
                )
                return None
            error = AvencError(
                "quality_target_unreachable",
                f"在编码器边界内没有候选满足 target_vmaf={cfg.quality.target_vmaf}、"
                f"p5_minimum={cfg.quality.p5_minimum}；共测试 {search.attempts} 个候选，"
                f"最佳 Mean VMAF={search.best_quality.vmaf.mean_vmaf:.3f}"
                if search.best_quality
                else "没有候选可用",
                details={
                    "attempts": search.attempts,
                    "target_vmaf": cfg.quality.target_vmaf,
                    "p5_minimum": cfg.quality.p5_minimum,
                    "best_quality": search.best_quality.model_dump(mode="json") if search.best_quality else None,
                },
            )
            record.error = ErrorDetail(code=error.code, message=error.message, hint=error.hint)
            self._finish_status(record, cfg, TaskStatus.QUALITY_TARGET_UNREACHABLE, error)
            return record
        # SEARCH_UNSTABLE
        error = AvencError(
            "search_unstable",
            search.unstable_reason or "搜索过程质量响应不稳定，无法确定可靠参数",
            details={
                "attempts": search.attempts,
                "unstable_events": search.unstable_events,
                "candidates": [c.model_dump(mode="json") for c in search.candidates],
            },
        )
        record.error = ErrorDetail(code=error.code, message=error.message, hint=error.hint)
        self._finish_status(record, cfg, TaskStatus.SEARCH_UNSTABLE, error)
        return record

    def _phase_encode(
        self,
        record: TaskRecord,
        cfg: AppConfig,
        info: MediaInfo,
        input_path: Path,
        final_path: Path,
        runtime: RuntimeBundle,
    ) -> None:
        self._emit(record, "phase_started", phase="encoding")
        primary = info.primary_video
        assert primary is not None
        overwrite = bool(record.options.get("overwrite", cfg.execution.overwrite))
        if final_path.exists() and not overwrite:
            raise OutputError(
                "output_exists",
                f"目标输出已存在且未指定 --overwrite：{final_path}",
                details={"output": str(final_path)},
            )
        container = infer_container(final_path)
        from avenc.services.output_manager import build_stream_policy

        policy = build_stream_policy(info, container, cfg)
        check_disk_space(final_path, cfg.execution.minimum_free_space_gb)
        temp_path = temp_output_path(final_path, record.task_id)
        for candidate_path in (temp_path,):
            if candidate_path.exists():
                try:
                    candidate_path.unlink()
                except OSError as exc:
                    raise OutputError(
                        "output_validation_failed", f"无法清理旧的临时输出文件 {candidate_path}：{exc}"
                    ) from exc
        encode_cfg = EncodeConfig(
            encoder=runtime.adapter.name,
            pix_fmt=record.pix_fmt,
            source_pix_fmt=primary.pix_fmt,
            bit_depth=primary.bit_depth,
            output_extension=container.extension,
            container_format=container.muxer,
            video_only=False,
        )
        # 先确保参数合法（也会触发 build_video_args 中的选项/边界校验）
        assert record.selected_quality is not None
        runtime.adapter.build_video_args(encode_cfg, record.selected_quality)
        command = build_full_encode_command(
            self.ffmpeg,
            runtime.adapter,
            input_path=input_path,
            output_path=temp_path,
            policy=policy,
            pix_fmt=record.pix_fmt,
            quality_value=float(record.selected_quality),
            container=container,
        )
        record.full_encode_command = command
        record.temp_output = str(temp_path)
        self._save(record)
        log_dir = self.paths.log_dir(record.task_id)
        log_dir.mkdir(parents=True, exist_ok=True)
        stderr_log = log_dir / "full_encode.stderr.log"
        last_progress_emit = [0.0]

        def on_start(pid: int) -> None:
            record.process = ProcessHandle(
                pid=pid,
                command=command,
                started_at=utc_now(),
                stage="full_encode",
                log_path=str(stderr_log),
            )
            try:
                self._save(record)
            except AvencError:
                pass
            self._emit(record, "process_started", stage="full_encode", pid=pid)

        def on_progress(snapshot: dict[str, str]) -> None:
            now = time.monotonic()
            out_time = parse_ffmpeg_time_us(snapshot.get("out_time_us") or snapshot.get("out_time"))
            percent: float | None = None
            if out_time is not None and info.duration > 0:
                percent = max(0.0, min(100.0, out_time / info.duration * 100.0))
            progress = ProgressInfo(
                stage="encoding",
                out_time_seconds=out_time,
                percent=percent,
                speed=snapshot.get("speed", ""),
                frame=snapshot.get("frame", ""),
            )
            if self.progress_callback is not None and (
                now - last_progress_emit[0] >= 0.5 or snapshot.get("progress") == "end"
            ):
                last_progress_emit[0] = now
                try:
                    self.progress_callback(progress)
                except Exception:
                    pass

        result = self.runner.run(
            command,
            timeout=cfg.execution.process_timeout_seconds,
            cancel_event=self.cancel_event,
            stderr_log_path=stderr_log,
            progress_callback=on_progress,
            on_start=on_start,
        )
        record.process = None
        self._save(record)
        self._emit(
            record,
            "process_finished",
            stage="full_encode",
            returncode=result.returncode,
            duration=round(result.duration_seconds, 3),
            cancelled=result.cancelled,
            timed_out=result.timed_out,
        )
        if result.cancelled:
            raise AvencError("interrupted", "正式编码进程被取消")
        if result.timed_out:
            raise AvencError(
                "process_timeout",
                f"正式编码超时被终止（timeout={cfg.execution.process_timeout_seconds}s）",
                details={"stderr_log_path": str(stderr_log)},
            )
        if not result.ok:
            code = "disk_space_insufficient" if result.failure_category == "disk_full" else "ffmpeg_failed"
            raise AvencError(
                code,
                f"正式编码 FFmpeg 失败（returncode={result.returncode}，分类={result.failure_category}）",
                details={
                    "command": command,
                    "returncode": result.returncode,
                    "failure_category": result.failure_category,
                    "stderr_tail": result.stderr_tail[-4000:],
                    "stderr_log_path": str(stderr_log),
                },
            )
        if not temp_path.exists():
            raise OutputError("output_missing", f"FFmpeg 退出码为 0 但未生成输出文件：{temp_path}")
        if temp_path.stat().st_size <= 0:
            raise OutputError("output_empty", f"输出文件大小为 0：{temp_path}")
        try:
            out_info = self.ffprobe.probe(temp_path)
        except AvencError as exc:
            raise OutputError(
                "output_not_probed",
                f"临时输出无法被 FFprobe 读取：{exc.message}",
                details={"temp": str(temp_path), "ffprobe_details": exc.details},
            ) from exc
        checks = validate_output_info(
            info,
            out_info,
            expected_codec=runtime.adapter.codec_name,
            policy=policy,
            container=container,
        )
        self._emit(
            record,
            "output_validated",
            checks=checks.model_dump(mode="json"),
            passed=not checks.failures,
        )
        decode_checks: list[Any] = []
        if cfg.verification.verify_output_decode:
            decode_checks = run_decode_checks(
                self.runner,
                self.ffmpeg,
                temp_path,
                out_info.duration,
                cfg.verification.decode_check_positions,
                timeout=cfg.execution.process_timeout_seconds,
                cancel_event=self.cancel_event,
            )
        validation_payload = {
            "checks": checks.model_dump(mode="json"),
            "decode_checks": [item.model_dump(mode="json") for item in decode_checks],
            "stream_policy": policy.model_dump(mode="json"),
            "container": container.extension,
            "muxer": container.muxer,
            "temp_path": str(temp_path),
            "temp_size_bytes": temp_path.stat().st_size,
        }
        record.output_validation = validation_payload
        if checks.failures:
            first = checks.failures[0]
            raise OutputError(
                str(first.get("code", "output_validation_failed")),
                f"输出校验失败：{first.get('message', '未知原因')}",
                details={"failures": checks.failures, "validation": validation_payload},
            )
        failed_decode = [item for item in decode_checks if not item.ok]
        if failed_decode:
            raise OutputError(
                "decode_check_failed",
                f"输出解码检查失败（位置 {[item.position for item in failed_decode]}）",
                details={"decode_checks": [item.model_dump(mode="json") for item in failed_decode]},
            )
        decode_warnings = [item for item in decode_checks if getattr(item, "warnings", None)]
        if decode_warnings:
            record.warnings = _dedupe(
                record.warnings
                + [
                    f"输出解码检查有 {len(decode_warnings)} 处 stderr 非致命告警，"
                    "详见 output_validation.decode_checks。"
                ]
            )
        record.output_verified = True
        record.stats["pending_commit"] = {
            "temp_path": str(temp_path),
            "final_path": str(final_path),
            "backup_path": str(backup_output_path(final_path, record.task_id)),
            "overwrite": overwrite,
            "temp_size_bytes": temp_path.stat().st_size,
        }
        self._save(record)
        commit_result = commit_output(temp_path, final_path, overwrite=overwrite, task_id=record.task_id)
        record.stats.pop("pending_commit", None)
        record.stats["commit"] = commit_result
        record.output_verified = True
        record.temp_output = None
        # 与提交结果同一次原子落盘标记 encoded，缩小崩溃窗口（避免“已提交但状态未记录”）
        if "encoded" not in record.completed_phases:
            record.completed_phases.append("encoded")
        self._save(record)
        self._emit(
            record,
            "output_committed",
            final_path=str(final_path),
            size_bytes=final_path.stat().st_size if final_path.exists() else None,
            replaced_existing=commit_result.get("replaced_existing", False),
        )
        self._emit(record, "phase_completed", phase="encoding")

    def _phase_verify(
        self,
        record: TaskRecord,
        cfg: AppConfig,
        info: MediaInfo,
        input_path: Path,
        final_path: Path,
        runtime: RuntimeBundle,
        materializer: SampleMaterializer,
    ) -> None:
        assert record.search_result is not None
        search = SearchResult.model_validate(record.search_result)
        search_candidate = search.selected or search.best_quality
        search_mean = search_candidate.vmaf.mean_vmaf if search_candidate else None
        assert record.input_fingerprint is not None
        search_plan, _manifest = self._load_sample_plan(record)
        if not final_path.exists():
            raise OutputError("output_missing", f"正式输出文件不存在：{final_path}")
        try:
            out_info = self.ffprobe.probe(final_path)
        except AvencError as exc:
            raise OutputError(
                "output_not_probed", f"正式输出无法被 FFprobe 读取：{exc.message}", details=exc.details
            ) from exc
        verification: VerificationResult | None = None
        if record.verification_result:
            verification = VerificationResult.model_validate(record.verification_result)

        if "verified" not in record.completed_phases:
            self._go(record, TaskStatus.VERIFYING, "independent verification")
            self._emit(record, "phase_started", phase="verifying")
            verify_plan = plan_verification_samples(
                info.duration, record.input_fingerprint, cfg, search_plan
            )
            if not verify_plan.segments:
                record.stats["verification_skipped"] = True
                note = (
                    "视频过短，无法生成与搜索样本完全不重叠的独立验证样本；"
                    "已跳过独立验证并标记 completed_with_warnings。"
                )
                record.warnings = _dedupe(record.warnings + [note])
                self._mark_phase(record, "verified")
                self._mark_phase(record, "expanded_verified")
                self._emit(record, "verification_skipped", reason="no_non_overlapping_segments")
            else:
                verify_manifest = materializer.materialize(
                    verify_plan,
                    input_path,
                    info,
                    timeout=cfg.execution.process_timeout_seconds,
                )
                record.verification_plan = {
                    "plan": verify_plan.model_dump(mode="json"),
                    "manifest": verify_manifest.model_dump(mode="json"),
                }
                self._save(record)
                verification = run_verification_stage(
                    config=cfg,
                    paths=self.paths,
                    runner=self.runner,
                    ffmpeg=self.ffmpeg,
                    evaluator=runtime.evaluator,
                    materializer=materializer,
                    task_id=record.task_id,
                    plan=verify_plan,
                    reference_manifest=verify_manifest,
                    output_path=final_path,
                    output_info=out_info,
                    stage="verification",
                    search_mean_vmaf=search_mean,
                )
                record.verification_result = verification.model_dump(mode="json")
                self._mark_phase(record, "verified")
                self._emit(
                    record,
                    "verification_completed",
                    stage="verification",
                    passed=verification.passed,
                    mean_vmaf=round(verification.aggregate.mean_vmaf, 3),
                    p5_vmaf=round(verification.aggregate.p5_vmaf, 3),
                    p1_vmaf=round(verification.aggregate.p1_vmaf, 3),
                    trigger_reasons=verification.trigger_reasons,
                    anomaly_count=len(verification.anomalies),
                    search_verify_diff=verification.search_verify_diff,
                )

        expanded: VerificationResult | None = None
        if record.expanded_result:
            expanded = VerificationResult.model_validate(record.expanded_result)
        if verification is not None and "expanded_verified" not in record.completed_phases and needs_expansion(verification):
            self._go(record, TaskStatus.EXPANDED_VERIFICATION, "expanded verification")
            self._emit(record, "phase_started", phase="expanded_verification")
            if record.expanded_plan:
                expanded_plan = SamplePlan.model_validate(record.expanded_plan["plan"])
            else:
                expanded_plan = plan_expanded_samples(
                    info.duration,
                    record.input_fingerprint,
                    cfg,
                    anomaly_starts_from(verification),
                )
                record.expanded_plan = {"plan": expanded_plan.model_dump(mode="json"), "manifest": None}
                self._save(record)
            if not expanded_plan.segments:
                expanded = None
                self._mark_phase(record, "expanded_verified")
            else:
                expanded_manifest = materializer.materialize(
                    expanded_plan,
                    input_path,
                    info,
                    timeout=cfg.execution.process_timeout_seconds,
                )
                record.expanded_plan = {
                    "plan": expanded_plan.model_dump(mode="json"),
                    "manifest": expanded_manifest.model_dump(mode="json"),
                }
                self._save(record)
                expanded = run_verification_stage(
                    config=cfg,
                    paths=self.paths,
                    runner=self.runner,
                    ffmpeg=self.ffmpeg,
                    evaluator=runtime.evaluator,
                    materializer=materializer,
                    task_id=record.task_id,
                    plan=expanded_plan,
                    reference_manifest=expanded_manifest,
                    output_path=final_path,
                    output_info=out_info,
                    stage="expanded_verification",
                    search_mean_vmaf=search_mean,
                )
                record.expanded_result = expanded.model_dump(mode="json")
                self._mark_phase(record, "expanded_verified")
                self._emit(
                    record,
                    "verification_completed",
                    stage="expanded_verification",
                    passed=expanded.passed,
                    mean_vmaf=round(expanded.aggregate.mean_vmaf, 3),
                    p5_vmaf=round(expanded.aggregate.p5_vmaf, 3),
                    p1_vmaf=round(expanded.aggregate.p1_vmaf, 3),
                    trigger_reasons=expanded.trigger_reasons,
                    anomaly_count=len(expanded.anomalies),
                    sample_plan_fingerprint=expanded_plan.plan_fingerprint,
                )
        elif "expanded_verified" not in record.completed_phases and verification is not None:
            # 无需扩大抽样
            self._mark_phase(record, "expanded_verified")

        # 汇总异常
        anomaly_items = []
        if verification is not None:
            anomaly_items.extend(verification.anomalies)
        if expanded is not None:
            anomaly_items.extend(expanded.anomalies)
        record.anomalies = [item.model_dump(mode="json") for item in merge_anomalies(anomaly_items)]

        degraded = bool(record.stats.get("degraded_best_effort", False))
        verification_skipped = bool(record.stats.get("verification_skipped", False))
        final_passed = final_verification_passed(verification, expanded)
        record.stats["satisfiable"] = bool(final_passed) and not degraded
        final_status = (
            TaskStatus.COMPLETED
            if (final_passed and not degraded and not verification_skipped)
            else TaskStatus.COMPLETED_WITH_WARNINGS
        )
        # 恢复场景下确保当前状态处于验证阶段，才能合法转换到最终完成态
        stage_status = (
            TaskStatus.EXPANDED_VERIFICATION if expanded is not None else TaskStatus.VERIFYING
        )
        if record.status != stage_status:
            if can_transition(record.status, stage_status):
                self._go(record, stage_status, "finalize verification")
            elif can_transition(record.status, TaskStatus.VERIFYING):
                self._go(record, TaskStatus.VERIFYING, "finalize verification")
        if verification_skipped:
            record.warnings = _dedupe(record.warnings)
        elif not final_passed:
            if (
                verification is not None
                and not verification.passed
                and expanded is not None
                and expanded.passed
            ):
                record.warnings = _dedupe(
                    record.warnings
                    + [
                        "独立验证发现异常区间；扩大抽样虽未复现异常，但按保守口径仍标记 "
                        "completed_with_warnings，详见异常报告。"
                    ]
                )
            else:
                record.warnings = _dedupe(
                    record.warnings
                    + ["最终验证未完全满足质量约束或存在异常区间；已保留正式输出并标记 completed_with_warnings，详见异常报告。"]
                )
        record.error = None
        self._finish_status(record, cfg, final_status, None)

    def _finish_status(
        self,
        record: TaskRecord,
        cfg: AppConfig,
        status: TaskStatus,
        error: AvencError | None,
    ) -> None:
        if error is not None:
            record.error = ErrorDetail(code=error.code, message=error.message, hint=error.hint)
        if record.status != status:
            previous_status = record.status
            if not can_transition(previous_status, status):
                # 兜底：仍以 force 记录状态转换历史，不丢弃失败信息与审计轨迹
                apply_transition(
                    record,
                    status,
                    phase=status.value,
                    reason=f"forced:{error.code if error else 'fallback'}",
                    force=True,
                )
                record.warnings = _dedupe(
                    record.warnings
                    + [f"状态转换兜底：{previous_status.value} -> {status.value}"]
                )
            else:
                apply_transition(record, status, phase=status.value, reason=error.code if error else "completed")
        else:
            record.phase = status.value
            record.updated_at = utc_now()
        record.process = None
        self._save(record)
        event_name = {
            TaskStatus.COMPLETED: "task_completed",
            TaskStatus.COMPLETED_WITH_WARNINGS: "task_completed_with_warnings",
            TaskStatus.QUALITY_TARGET_UNREACHABLE: "task_quality_target_unreachable",
            TaskStatus.SEARCH_UNSTABLE: "task_search_unstable",
            TaskStatus.FAILED: "task_failed",
            TaskStatus.INTERRUPTED: "task_interrupted",
            TaskStatus.CANCELLED: "task_cancelled",
        }.get(status, "task_status")
        self._emit(record, event_name, status=status.value, error_code=error.code if error else None)
        self._finalize_report(record, cfg)

    def _finalize_report(self, record: TaskRecord, cfg: AppConfig) -> None:
        try:
            paths_written = write_task_reports(self.paths, record, list(cfg.storage.report_formats))
        except AvencError as exc:
            record.warnings = _dedupe(record.warnings + [f"报告写入失败：{exc.message}"])
            return
        except Exception as exc:  # noqa: BLE001 - 报告失败不能掩盖任务终态
            record.warnings = _dedupe(
                record.warnings + [f"报告写入发生未预期错误：{type(exc).__name__}: {exc}"]
            )
            return
        if paths_written.get("report_path"):
            record.report_path = paths_written["report_path"]
        if paths_written.get("anomaly_report_path"):
            record.anomaly_report_path = paths_written["anomaly_report_path"]
        try:
            self._save(record)
        except AvencError:
            pass

    def _handle_failure(self, record: TaskRecord, cfg: AppConfig, exc: AvencError) -> None:
        record.process = None
        if exc.code == "cancelled" and self.interrupt_event.is_set():
            # 批量并行 worker 中 Ctrl+C 通过 cancel_event 取消子进程；
            # 对用户而言这是中断而非普通取消，状态必须记为 interrupted（退出码 8）。
            exc = AvencError("interrupted", "任务被用户中断（Ctrl+C）")
        if exc.code == "interrupted":
            target = TaskStatus.INTERRUPTED
        elif exc.code == "cancelled":
            target = TaskStatus.CANCELLED
        else:
            target = TaskStatus.FAILED
        # 隔离 / 清理未完成的临时输出：绝不能把 partial 文件当作正式结果
        if record.temp_output:
            temp_path = Path(record.temp_output)
            final_path = Path(record.output_path)
            if temp_path.exists():
                keep = cfg.storage.keep_failed_temp
                quarantined = isolate_temp_file(temp_path, record.task_id, keep=keep)
                if quarantined:
                    # 将隔离文件移动到任务工作目录，避免污染输出目录
                    try:
                        dest_dir = self.paths.encode_dir(record.task_id)
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        dest = dest_dir / Path(quarantined).name
                        os.replace(quarantined, dest)
                        record.stats["quarantined_temp"] = str(dest)
                    except OSError:
                        record.stats["quarantined_temp"] = quarantined
                else:
                    record.stats.setdefault("temp_removed", True)
            record.stats.pop("pending_commit", None)
            record.temp_output = None
            if target == TaskStatus.FAILED and final_path.exists() and record.stats.get("commit"):
                # 已提交的正式输出不受后续验证失败影响（保留并记录）
                pass
        self._finish_status(record, cfg, target, exc)

    def _handle_unexpected_exception(
        self, record: TaskRecord, cfg: AppConfig, exc: Exception
    ) -> None:
        """未预期异常兜底：写堆栈日志、事件，任务落 FAILED 并生成报告。"""
        log_path: str | None = None
        try:
            internal_log = self.paths.logs_dir / f"internal_error_{record.task_id}.log"
            internal_log.parent.mkdir(parents=True, exist_ok=True)
            internal_log.write_text(
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                encoding="utf-8",
            )
            log_path = str(internal_log)
        except OSError:
            log_path = None
        wrapped = AvencError(
            "internal_error",
            f"任务执行发生未预期内部错误：{type(exc).__name__}: {exc}",
            details={"exception_type": type(exc).__name__, "log_path": log_path},
        )
        if log_path:
            record.warnings = _dedupe(record.warnings + [f"内部错误堆栈已写入日志：{log_path}"])
        self._emit(
            record,
            "internal_error",
            exception_type=type(exc).__name__,
            message=str(exc),
            log_path=log_path,
        )
        try:
            self._handle_failure(record, cfg, wrapped)
        except Exception:  # noqa: BLE001 - 收尾再次失败时至少保存失败状态
            try:
                record.error = ErrorDetail(
                    code=wrapped.code, message=wrapped.message, hint=wrapped.hint
                )
                record.status = TaskStatus.FAILED
                record.phase = TaskStatus.FAILED.value
                record.process = None
                self._save(record)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # 恢复逻辑
    # ------------------------------------------------------------------
    def _recover_pending(self, record: TaskRecord, cfg: AppConfig) -> None:
        process = record.process
        if process is not None and process.pid:
            self._emit(record, "recovery_stale_process_detected", pid=process.pid, stage=process.stage)
            if self._terminate_stale_ffmpeg(process.pid):
                record.warnings = _dedupe(
                    record.warnings + [f"恢复时终止了上次遗留的 FFmpeg 进程 pid={process.pid}"]
                )
            record.process = None
            self._save(record)
        if "encoded" in record.completed_phases:
            return
        pending = record.stats.get("pending_commit")
        if not isinstance(pending, dict):
            return
        temp_path = Path(str(pending.get("temp_path", "")))
        final_path = Path(str(pending.get("final_path", record.output_path)))
        backup_value = pending.get("backup_path")
        backup_path = (
            Path(str(backup_value)) if backup_value else backup_output_path(final_path, record.task_id)
        )
        restored_backup = False
        if backup_path.exists() and not final_path.exists():
            # 崩溃发生在“旧输出改名备份”与“临时文件替换为正式文件”之间：先恢复旧输出
            try:
                restore_backup_output(backup_path, final_path)
                restored_backup = True
            except OSError as exc:
                raise OutputError(
                    "output_validation_failed",
                    f"恢复时无法从覆盖备份恢复旧输出 {backup_path}：{exc}",
                    details={"pending_commit": pending},
                ) from exc
            record.warnings = _dedupe(
                record.warnings + [f"恢复时已从覆盖备份恢复旧输出：{backup_path.name}"]
            )
            self._emit(record, "recovery_backup_restored", backup=str(backup_path), final=str(final_path))
        if temp_path.exists():
            # 提交未完成：删除临时文件并重新编码（保证输出由本任务本次验证后产生）
            try:
                temp_path.unlink()
            except OSError:
                pass
        elif not restored_backup and final_path.exists() and final_path.stat().st_size > 0:
            # 原子 rename 已完成但状态未落盘：验证最终文件后接管为 encoded
            try:
                out_info = self.ffprobe.probe(final_path)
                primary = out_info.primary_video
                expected_codec = "av1" if record.encoder == "av1_nvenc" else "hevc"
                expected_size = pending.get("temp_size_bytes")
                size_matches = (
                    expected_size is None or final_path.stat().st_size == int(expected_size)
                )
                if primary is not None and primary.codec_name == expected_codec and size_matches:
                    record.stats["recovered_commit"] = True
                    record.stats.pop("pending_commit", None)
                    record.output_verified = True
                    record.temp_output = None
                    if backup_path.exists():
                        try:
                            backup_path.unlink()
                        except OSError:
                            record.warnings = _dedupe(
                                record.warnings
                                + [f"提交已完成但旧输出备份未能删除：{backup_path}"]
                            )
                    if "encoded" not in record.completed_phases:
                        record.completed_phases.append("encoded")
                    self._save(record)
                    self._emit(record, "recovery_commit_adopted", output=str(final_path))
                    return
            except AvencError:
                pass
            if backup_path.exists():
                # 最终文件校验失败：恢复旧输出备份再报错，避免旧输出丢失
                try:
                    restore_backup_output(backup_path, final_path)
                except OSError:
                    pass
                else:
                    record.stats.pop("pending_commit", None)
                    record.temp_output = None
                    record.warnings = _dedupe(
                        record.warnings + [f"恢复时最终文件校验失败，已恢复旧输出备份：{backup_path.name}"]
                    )
                    self._save(record)
                    self._emit(
                        record,
                        "recovery_backup_restored",
                        backup=str(backup_path),
                        final=str(final_path),
                    )
                    raise OutputError(
                        "output_validation_failed",
                        f"恢复时发现未完成的提交且最终文件校验失败，已恢复旧输出备份：{final_path}",
                        details={"pending_commit": pending, "restored_backup": True},
                    )
            raise OutputError(
                "output_validation_failed",
                f"恢复时发现未完成的提交且最终文件校验失败：{final_path}",
                details={"pending_commit": pending},
            )
        record.stats.pop("pending_commit", None)
        self._save(record)

    def _terminate_stale_ffmpeg(self, pid: int) -> bool:
        """仅当 pid 仍对应 ffmpeg/ffprobe 进程时终止，避免误杀被复用的 PID。"""
        try:
            if os.name == "nt":
                result = subprocess.run(
                    ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                output = (result.stdout or "").lower()
                if "ffmpeg" not in output and "ffprobe" not in output:
                    return False
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                return True
            import signal

            result = subprocess.run(
                ["ps", "-p", str(pid), "-o", "comm="],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            comm = (result.stdout or "").lower()
            if "ffmpeg" not in comm and "ffprobe" not in comm:
                return False
            os.kill(pid, signal.SIGTERM)
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    # ------------------------------------------------------------------
    # 查询 / 恢复入口
    # ------------------------------------------------------------------
    def get_task(self, task_id: str) -> TaskRecord:
        return self.store.load(task_id)

    def list_tasks(self) -> list[TaskRecord]:
        return self.store.list_tasks()

    def resume_task(self, task_id: str) -> TaskRecord:
        record = self.store.load(task_id)
        if record.status not in RESUMABLE_STATUSES:
            raise TaskError(
                "task_state_invalid",
                f"任务 {task_id} 当前状态为 {record.status.value}，不在可恢复范围内；"
                "请使用 avenc encode 创建新任务",
                details={"task_id": task_id, "status": record.status.value},
            )
        self._emit(record, "task_resume_requested", status=record.status.value, completed_phases=list(record.completed_phases))
        return self.run_record(record, resume=True)

    def resume_incomplete_tasks(self) -> list[TaskRecord]:
        records: list[TaskRecord] = []
        for record in self.store.incomplete_tasks():
            try:
                records.append(self.resume_task(record.task_id))
            except AvencError as exc:
                if exc.code == "task_already_running":
                    self._warn(f"任务 {record.task_id} 正在运行，跳过恢复")
                    continue
                failed_record = self.store.load(record.task_id)
                failed_record.error = ErrorDetail(code=exc.code, message=exc.message, hint=exc.hint)
                if can_transition(failed_record.status, TaskStatus.FAILED):
                    apply_transition(failed_record, TaskStatus.FAILED, phase="resume", reason=exc.code)
                self._save(failed_record)
                self._finalize_report(failed_record, self._task_config(failed_record))
                records.append(failed_record)
        return records

    # ------------------------------------------------------------------
    # dry-run（不创建任务、不写状态文件）
    # ------------------------------------------------------------------
    def dry_run(
        self,
        input_path: Path,
        options: EncodeOptions | None = None,
    ) -> dict[str, Any]:
        options = options or EncodeOptions()
        cfg = self.config
        diag = self.diagnostics()
        env = diag.environment
        input_path = input_path.resolve()
        encoder = self.resolve_encoder(cfg, env, options.encoder)
        overwrite = cfg.execution.overwrite if options.overwrite is None else options.overwrite
        allow_best_effort = (
            cfg.search.allow_best_effort
            if options.allow_best_effort is None
            else options.allow_best_effort
        )
        final_path = resolve_output_path(
            input_path,
            output=options.output,
            output_dir=options.output_dir,
            overwrite=overwrite,
            check_overwrite=False,
            create_parents=False,
        )
        output_collision = final_path.exists() and not overwrite
        info = probe_media(self.ffprobe, input_path)
        warnings = preflight_input(info, cfg)
        if output_collision:
            warnings.append(
                f"目标输出已存在且未指定 --overwrite：{final_path}；实际运行时将因 output_exists 失败。"
            )
        backend = self._resolve_backend(cfg, env, options.vmaf_backend)
        record_stub = TaskRecord(
            task_id="dryrun",
            input_path=str(input_path),
            output_path=str(final_path),
            encoder=encoder,
            config_snapshot=cfg.model_dump(mode="json"),
            options={"vmaf_backend": options.vmaf_backend, "allow_best_effort": allow_best_effort},
        )
        runtime = self.prepare_runtime(record_stub, cfg)
        primary = info.primary_video
        assert primary is not None
        pix_fmt = runtime.adapter.map_pixel_format(primary.pix_fmt, runtime.capabilities.pixel_formats or None)
        digest = sha256_file(input_path)
        plan = plan_search_samples(info.duration, digest, cfg)
        container = infer_container(final_path)
        from avenc.services.output_manager import build_stream_policy

        policy = build_stream_policy(info, container, cfg)
        sample0 = plan.segments[0]
        sample_cmd = build_sample_encode_command(
            self.ffmpeg,
            runtime.adapter,
            input_path=input_path,
            video_stream_index=primary.index,
            start=sample0.start,
            duration=sample0.duration,
            pix_fmt=pix_fmt,
            quality_value=runtime.adapter.get_search_bounds().initial_value,
            output_path=self.paths.encode_dir("dryrun") / "sample_seg_000.mkv",
        )
        full_cmd = build_full_encode_command(
            self.ffmpeg,
            runtime.adapter,
            input_path=input_path,
            output_path=temp_output_path(final_path, "dryrun"),
            policy=policy,
            pix_fmt=pix_fmt,
            quality_value=float(runtime.adapter.get_search_bounds().initial_value),
            container=container,
        )
        request = VmafRequest(
            reference_path=str(self.paths.sample_dir(digest) / "ref_search_000.mkv"),
            distorted_path=str(self.paths.encode_dir("dryrun") / "sample_seg_000.mkv"),
            log_path=str(self.paths.encode_dir("dryrun") / "vmaf_000.json"),
            model=cfg.vmaf.model,
            n_subsample=plan.n_subsample,
            threads=cfg.vmaf.threads,
        )
        vmaf_cmd = [
            self.ffmpeg.executable or "ffmpeg",
            *self.ffmpeg.build_base_args(),
            *runtime.evaluator.build_input_args(request, None),
            "-lavfi",
            runtime.evaluator.build_filtergraph(request, "vmaf_000.json", None),
            "-f",
            "null",
            "-",
        ]
        bounds = runtime.adapter.get_search_bounds()
        return {
            "ok": True,
            "mode": "dry_run",
            "state_modified": False,
            "avenc_version": __version__,
            "input": {"path": str(input_path), "sha256": digest, "summary": info.summary()},
            "output_path": str(final_path),
            "output_exists": output_collision,
            "temp_output_sample": str(temp_output_path(final_path, "dryrun")),
            "overwrite": overwrite,
            "allow_best_effort": allow_best_effort,
            "encoder": encoder,
            "vmaf_backend": backend,
            "pixel_format": pix_fmt,
            "container": {"extension": container.extension, "muxer": container.muxer},
            "config_hash": cfg.config_hash(),
            "config": cfg.model_dump(mode="json"),
            "working_dirs": {
                "data_dir": str(self.paths.data_dir),
                "state_dir": str(self.paths.state_dir),
                "temp_dir": str(self.paths.temp_dir),
                "sample_cache_dir": str(self.paths.sample_dir(digest)),
                "reports_dir": str(self.paths.reports_dir),
                "logs_dir": str(self.paths.log_dir("dryrun")),
            },
            "quality": cfg.quality.model_dump(mode="json"),
            "search_bounds": bounds.model_dump(mode="json"),
            "sampling_plan": plan.model_dump(mode="json"),
            "stream_policy": policy.model_dump(mode="json"),
            "warnings": warnings,
            "capabilities": {
                "encoder": runtime.capabilities.model_dump(mode="json"),
                "evaluator": diag.evaluators[backend].model_dump(mode="json") if backend in diag.evaluators else None,
            },
            "commands": {
                "sample_encode": sample_cmd,
                "vmaf": vmaf_cmd,
                "full_encode": full_cmd,
            },
            "notes": [
                "dry-run 仅解析配置、路径、能力与命令模板，不创建任务状态文件，不执行编码或 VMAF。",
                "参考样本与临时输出路径为真实运行时的目标位置示例。",
            ],
        }
