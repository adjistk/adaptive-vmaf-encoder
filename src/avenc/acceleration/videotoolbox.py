"""macOS Apple Silicon 与 VideoToolbox 能力检测。"""

from __future__ import annotations

from pydantic import BaseModel, Field

from avenc.models.environment import RuntimeEnvironment
from avenc.services.ffmpeg import FFmpegService


class VideoToolboxCapabilities(BaseModel):
    is_macos: bool = False
    is_arm64: bool = False
    is_apple_silicon: bool = False
    encoder_present: bool = False
    qscale_option_detected: bool = False
    q_option_type: str | None = None
    pixel_formats: list[str] = Field(default_factory=list)
    libvmaf_cpu_available: bool = False
    reasons: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def summary(self) -> dict[str, object]:
        return self.model_dump()


def detect_videotoolbox_capabilities(
    env: RuntimeEnvironment, ffmpeg: FFmpegService | None
) -> VideoToolboxCapabilities:
    caps = VideoToolboxCapabilities(
        is_macos=env.is_macos,
        is_arm64=env.is_arm64,
        is_apple_silicon=env.is_apple_silicon,
    )
    caps.libvmaf_cpu_available = env.ffmpeg_available and "libvmaf" in env.ffmpeg_filters
    if not env.is_macos:
        caps.reasons.append("非 macOS 平台，不使用 VideoToolbox")
        return caps
    if not env.is_arm64:
        caps.reasons.append("当前 macOS 不是 ARM64（Apple Silicon），不受支持")
        return caps
    if not env.ffmpeg_available:
        caps.reasons.append(env.ffmpeg_error or "FFmpeg 不可用")
        return caps
    caps.encoder_present = "hevc_videotoolbox" in env.ffmpeg_encoders
    if not caps.encoder_present:
        caps.reasons.append("当前 FFmpeg 构建不包含 hevc_videotoolbox 编码器")
    if not caps.libvmaf_cpu_available:
        caps.reasons.append("当前 FFmpeg 构建不包含 CPU libvmaf 滤镜")
    if ffmpeg is not None and caps.encoder_present:
        help_obj = ffmpeg.encoder_help("hevc_videotoolbox")
        if help_obj is None:
            caps.reasons.append("无法读取 hevc_videotoolbox 编码器选项")
        else:
            caps.pixel_formats = list(help_obj.supported_pixel_formats)
    # QScale (-q:v) 是 FFmpeg CLI 通用选项而非编码器 AVOption，
    # 其真实可用性由编码器适配器的 -q:v 60 smoke test 结果回填。
    return caps
