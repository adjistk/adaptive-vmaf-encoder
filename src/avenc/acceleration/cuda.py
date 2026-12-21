"""NVIDIA CUDA / NVDEC / NVENC 相关能力检测（基于真实环境事实，不仅凭系统名称）。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from avenc.models.environment import RuntimeEnvironment

CUDID_DECODERS = ("hevc_cuvid", "av1_cuvid", "h264_cuvid")


class CudaCapabilities(BaseModel):
    nvidia_gpu_detected: bool = False
    gpu_name: str | None = None
    driver_version: str | None = None
    cuda_hwaccel: bool = False
    nvdec_decoders: list[str] = Field(default_factory=list)
    nvdec_available: bool = False
    scale_cuda_available: bool = False
    scale_npp_available: bool = False
    libvmaf_cuda_available: bool = False
    libvmaf_cuda_notes: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)

    def summary(self) -> dict[str, object]:
        return self.model_dump()


def detect_cuda_capabilities(env: RuntimeEnvironment) -> CudaCapabilities:
    caps = CudaCapabilities()
    gpu = env.primary_gpu
    caps.nvidia_gpu_detected = bool(env.gpus)
    caps.gpu_name = gpu.name if gpu else None
    caps.driver_version = gpu.driver_version if gpu else None
    if not caps.nvidia_gpu_detected:
        caps.reasons.append(env.nvidia_error or "未检测到 NVIDIA GPU（nvidia-smi 不可用或无设备）")
    caps.cuda_hwaccel = "cuda" in env.ffmpeg_hwaccels
    if env.ffmpeg_available and not caps.cuda_hwaccel:
        caps.reasons.append("FFmpeg 未提供 cuda hwaccel（需要 --enable-cuda 构建）")
    caps.nvdec_decoders = [name for name in CUDID_DECODERS if name in env.ffmpeg_decoders]
    # 使用通用 cuda hwaccel 解码（不强制 CUVID 专用解码器）；同时记录 cuvid 解码器存在情况
    caps.nvdec_available = caps.cuda_hwaccel and caps.nvidia_gpu_detected and env.ffmpeg_available
    if env.ffmpeg_available and caps.nvidia_gpu_detected and not caps.nvdec_available:
        caps.reasons.append("NVDEC 不可用：缺少 cuda hwaccel")
    caps.scale_cuda_available = "scale_cuda" in env.ffmpeg_filters
    caps.scale_npp_available = "scale_npp" in env.ffmpeg_filters
    caps.libvmaf_cuda_available = "libvmaf_cuda" in env.ffmpeg_filters
    if env.ffmpeg_available:
        if not caps.scale_cuda_available:
            caps.reasons.append("FFmpeg 缺少 scale_cuda 滤镜")
        if not caps.libvmaf_cuda_available:
            caps.libvmaf_cuda_notes.append(
                "当前 FFmpeg 构建不包含 libvmaf_cuda 滤镜；Windows 默认 CUDA VMAF 路径将明确失败，"
                "可显式使用 --vmaf-backend cpu（前提是配置允许且 libvmaf 可用）。"
            )
            caps.reasons.append("FFmpeg 缺少 libvmaf_cuda 滤镜")
    else:
        caps.reasons.append(env.ffmpeg_error or "FFmpeg 不可用")
    return caps
