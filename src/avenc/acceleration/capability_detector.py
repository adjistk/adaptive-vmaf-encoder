"""平台环境事实收集与完整能力检测（doctor / 编排器共用）。"""

from __future__ import annotations

import platform
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from avenc import __version__
from avenc.acceleration.cuda import CudaCapabilities, detect_cuda_capabilities
from avenc.acceleration.videotoolbox import (
    VideoToolboxCapabilities,
    detect_videotoolbox_capabilities,
)
from avenc.encoders.base import EncoderCapabilities, encode_adapter_factory
from avenc.errors import EXIT_ENVIRONMENT, EXIT_OK, EXIT_PARTIAL, EXIT_UNSUPPORTED
from avenc.evaluators.base import EvaluatorCapabilities
from avenc.evaluators.libvmaf_cpu import LibVmafCpuEvaluator
from avenc.evaluators.libvmaf_cuda import LibVmafCudaEvaluator
from avenc.models.encode_config import AppConfig
from avenc.models.environment import SUPPORTED_PLATFORM_TYPES, GpuInfo, RuntimeEnvironment
from avenc.services.ffmpeg import FFmpegInfo, FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

DIAGNOSTICS_SCHEMA_VERSION = 1
TARGET_ENCODERS = ("hevc_nvenc", "av1_nvenc", "hevc_videotoolbox")


class Diagnostics(BaseModel):
    schema_version: int = DIAGNOSTICS_SCHEMA_VERSION
    generated_at: str = ""
    avenc_version: str = __version__
    status: Literal["ok", "partial", "severe"] = "ok"
    exit_code: int = EXIT_OK
    environment: RuntimeEnvironment
    cuda: CudaCapabilities | None = None
    videotoolbox: VideoToolboxCapabilities | None = None
    encoders: dict[str, EncoderCapabilities] = Field(default_factory=dict)
    evaluators: dict[str, EvaluatorCapabilities] = Field(default_factory=dict)
    issues: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def to_json_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def detect_environment(
    runner: ProcessRunner,
    ffmpeg_service: FFmpegService,
    ffprobe_service: FFprobeService,
) -> RuntimeEnvironment:
    """收集平台、FFmpeg/FFprobe 与 NVIDIA GPU 的真实环境事实。"""
    uname = platform.uname()
    machine = (uname.machine or platform.machine() or "").lower()
    machine_arch = platform.architecture()[0] if platform.architecture() else ""
    is_arm64 = machine in {"arm64", "aarch64"} or machine_arch == "64bit" and machine.startswith("arm")
    is_windows = sys.platform.startswith("win")
    is_macos = sys.platform == "darwin"
    is_linux = sys.platform.startswith("linux")
    is_apple_silicon = is_macos and is_arm64

    env = RuntimeEnvironment(
        os_name=uname.system or platform.system(),
        sys_platform=sys.platform,
        machine=machine,
        architecture=machine_arch,
        is_windows=is_windows,
        is_macos=is_macos,
        is_linux=is_linux,
        is_arm64=is_arm64,
        is_apple_silicon=is_apple_silicon,
        python_version=platform.python_version(),
        avenc_version=__version__,
        ffmpeg_executable=ffmpeg_service.executable,
        ffprobe_executable=ffprobe_service.executable,
        ffmpeg_available=ffmpeg_service.available,
        ffprobe_available=ffprobe_service.available,
    )

    if ffmpeg_service.available:
        try:
            info: FFmpegInfo = ffmpeg_service.info()
            env.ffmpeg_version = info.version
            env.ffmpeg_version_line = info.version_line
            env.ffmpeg_configuration = info.configuration
            env.ffmpeg_configuration_digest = info.configuration_digest
            env.ffmpeg_built_with = info.built_with
            env.ffmpeg_encoders = sorted(ffmpeg_service.list_encoders())
            env.ffmpeg_decoders = sorted(ffmpeg_service.list_decoders())
            env.ffmpeg_filters = sorted(ffmpeg_service.list_filters())
            env.ffmpeg_hwaccels = sorted(ffmpeg_service.list_hwaccels())
            env.ffmpeg_supports_libvmaf = "libvmaf" in env.ffmpeg_filters
            env.ffmpeg_supports_libvmaf_cuda = "libvmaf_cuda" in env.ffmpeg_filters
        except Exception as exc:  # noqa: BLE001 - 环境探测需要把所有失败转为诊断信息
            env.ffmpeg_available = False
            env.ffmpeg_error = str(exc)
    else:
        env.ffmpeg_error = "未找到 ffmpeg 可执行文件（PATH 或 AVENC_FFMPEG）"

    if ffprobe_service.available:
        try:
            ffprobe_service.version()
        except Exception as exc:  # noqa: BLE001
            env.ffprobe_available = False
            env.ffprobe_error = str(exc)
    else:
        env.ffprobe_error = "未找到 ffprobe 可执行文件（PATH 或 AVENC_FFPROBE）"

    # NVIDIA GPU（nvidia-smi 实际查询，而不是仅看操作系统名称）
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        result = runner.run(
            [
                nvidia_smi,
                "--query-gpu=index,name,driver_version,memory.total,pci.bus_id",
                "--format=csv,noheader,nounits",
            ],
            timeout=20,
        )
        if result.ok and result.stdout.strip():
            env.nvidia_smi_available = True
            gpus: list[GpuInfo] = []
            for line in result.stdout.strip().splitlines():
                parts = [part.strip() for part in line.split(",")]
                if len(parts) < 4:
                    continue
                try:
                    index = int(parts[0])
                except ValueError:
                    index = len(gpus)
                memory_mb: int | None = None
                try:
                    memory_mb = int(float(parts[3].split()[0]))
                except (ValueError, IndexError):
                    memory_mb = None
                gpus.append(
                    GpuInfo(
                        index=index,
                        name=parts[1],
                        driver_version=parts[2] or None,
                        memory_total_mb=memory_mb,
                        pci_bus_id=parts[4] if len(parts) >= 5 else None,
                    )
                )
            env.gpus = gpus
        else:
            env.nvidia_error = (
                result.stderr_tail.strip()
                or f"nvidia-smi 执行失败（returncode={result.returncode}）"
            )
    else:
        env.nvidia_error = "nvidia-smi 不在 PATH 中"

    if is_windows:
        env.platform_type = "windows_nvidia" if env.gpus else "windows_unsupported"
    elif is_macos:
        env.platform_type = "macos_apple_silicon" if is_apple_silicon else "macos_unsupported"
    elif is_linux:
        env.platform_type = "linux_unsupported"
    else:
        env.platform_type = "other_unsupported"
    return env


def _make_runner(config: AppConfig) -> ProcessRunner:
    return ProcessRunner(default_timeout=config.execution.process_timeout_seconds)


def _evaluate_status(
    env: RuntimeEnvironment,
    encoders: dict[str, EncoderCapabilities],
    evaluators: dict[str, EvaluatorCapabilities],
    issues: list[str],
    warnings: list[str],
) -> tuple[Literal["ok", "partial", "severe"], int]:
    if not env.ffmpeg_available or not env.ffprobe_available:
        if not env.ffmpeg_available:
            issues.append(env.ffmpeg_error or "FFmpeg 不可用")
        if not env.ffprobe_available:
            issues.append(env.ffprobe_error or "FFprobe 不可用")
        return "severe", EXIT_ENVIRONMENT
    if env.platform_type not in SUPPORTED_PLATFORM_TYPES:
        issues.append(
            f"不受支持的平台：{env.platform_type}（第一版仅正式支持 Windows NVIDIA 与 macOS Apple Silicon ARM64）"
        )
        return "severe", EXIT_UNSUPPORTED

    if env.platform_type == "windows_nvidia":
        platform_encoders = ["hevc_nvenc", "av1_nvenc"]
        default_backend = "cuda"
        platform_evaluators = ["cuda", "cpu"]
    else:
        platform_encoders = ["hevc_videotoolbox"]
        default_backend = "cpu"
        platform_evaluators = ["cpu"]

    available_encoders = [name for name in platform_encoders if encoders.get(name) and encoders[name].available]
    for name in platform_encoders:
        enc_caps = encoders.get(name)
        if enc_caps is None or not enc_caps.available:
            reason = enc_caps.reason if enc_caps else "未检测"
            issues.append(f"编码器 {name} 不可用：{reason}")

    for backend in platform_evaluators:
        ev_caps = evaluators.get(backend)
        if ev_caps is None or not ev_caps.available:
            reason = ev_caps.reason if ev_caps else "未检测"
            issues.append(f"VMAF 后端 {backend} 不可用：{reason}")

    if not available_encoders:
        return "severe", EXIT_UNSUPPORTED

    default_eval = evaluators.get(default_backend)
    any_evaluator_available = any(
        evaluators.get(name) is not None and evaluators[name].available for name in platform_evaluators
    )
    if not any_evaluator_available:
        issues.append("没有任何可用的 VMAF 评估后端，无法完成质量闭环")
        return "severe", EXIT_UNSUPPORTED

    if not (default_eval and default_eval.available):
        warnings.append(
            f"平台默认 VMAF 后端 {default_backend} 不可用；可使用显式后端（需配置允许，如 --vmaf-backend cpu）"
        )
    if len(available_encoders) < len(platform_encoders):
        warnings.append(
            f"部分平台编码器不可用：{', '.join(n for n in platform_encoders if n not in available_encoders)}"
        )
    partial = bool(warnings) or len(available_encoders) < len(platform_encoders) or not (
        default_eval and default_eval.available
    )
    if partial:
        return "partial", EXIT_PARTIAL
    return "ok", EXIT_OK


def run_capability_detection(
    config: AppConfig,
    *,
    runner: ProcessRunner | None = None,
    ffmpeg_service: FFmpegService | None = None,
    ffprobe_service: FFprobeService | None = None,
    smoke_workspace: Path | None = None,
) -> Diagnostics:
    """执行完整能力检测：环境事实 + 编码器（含 smoke test）+ VMAF 后端（含 smoke test）。"""
    runner = runner or _make_runner(config)
    ffmpeg_service = ffmpeg_service or FFmpegService(runner)
    ffprobe_service = ffprobe_service or FFprobeService(runner)
    env = detect_environment(runner, ffmpeg_service, ffprobe_service)
    cuda_caps = detect_cuda_capabilities(env)
    vt_caps = detect_videotoolbox_capabilities(env, ffmpeg_service)

    encoders: dict[str, EncoderCapabilities] = {}
    for name in TARGET_ENCODERS:
        adapter = encode_adapter_factory(name, config, ffmpeg_service, smoke_workspace=smoke_workspace)
        encoders[name] = adapter.detect_capabilities(env)

    hevc_vt_caps = encoders.get("hevc_videotoolbox")
    if vt_caps.encoder_present and vt_caps.is_apple_silicon and hevc_vt_caps is not None:
        smoke = hevc_vt_caps.smoke_test
        vt_caps.qscale_option_detected = bool(hevc_vt_caps.available and smoke is not None and smoke.ok)
        if vt_caps.qscale_option_detected:
            vt_caps.notes.append("QScale (-q:v 60) 已通过真实短片段编码 smoke test 验证。")
        else:
            reason = hevc_vt_caps.reason or "hevc_videotoolbox QScale smoke test 未通过"
            if reason not in vt_caps.reasons:
                vt_caps.reasons.append(reason)

    cpu_eval = LibVmafCpuEvaluator(
        runner,
        ffmpeg_service,
        ffprobe_service,
        allow_pixel_format_conversion=config.vmaf.allow_implicit_pixel_depth_conversion,
        threads=config.vmaf.threads,
        timeout=config.execution.process_timeout_seconds,
        try_videotoolbox_decode=bool(
            env.is_macos and config.apple_silicon.acceleration.videotoolbox_decode is not False
        ),
    )
    cuda_eval = LibVmafCudaEvaluator(
        runner,
        ffmpeg_service,
        ffprobe_service,
        allow_pixel_format_conversion=config.vmaf.allow_implicit_pixel_depth_conversion,
        threads=config.vmaf.threads,
        timeout=config.execution.process_timeout_seconds,
        use_nvdec=config.nvidia.acceleration.nvdec,
        use_scale_cuda=config.nvidia.acceleration.scale_cuda,
        scale_npp=config.nvidia.acceleration.scale_npp,
    )
    evaluators: dict[str, EvaluatorCapabilities] = {
        "cpu": cpu_eval.detect_capabilities(env),
        "cuda": cuda_eval.detect_capabilities(env),
    }

    issues: list[str] = []
    warnings: list[str] = []
    cuda_notes = list(cuda_caps.libvmaf_cuda_notes)
    status, exit_code = _evaluate_status(env, encoders, evaluators, issues, warnings)
    warnings.extend(cuda_notes)

    return Diagnostics(
        generated_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
        avenc_version=__version__,
        status=status,
        exit_code=exit_code,
        environment=env,
        cuda=cuda_caps,
        videotoolbox=vt_caps,
        encoders=encoders,
        evaluators=evaluators,
        issues=issues,
        warnings=warnings,
    )


def resolve_default_vmaf_backend(config: AppConfig, env: RuntimeEnvironment) -> str:
    """按平台策略给出默认 VMAF 后端（不做静默回退）。"""
    if env.is_windows:
        return config.vmaf.windows_default_backend
    if env.is_macos:
        return config.vmaf.macos_default_backend
    return config.vmaf.macos_default_backend
