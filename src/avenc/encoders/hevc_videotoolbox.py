"""macOS Apple Silicon HEVC VideoToolbox 编码器适配器。"""

from __future__ import annotations

import tempfile
from pathlib import Path

from avenc.encoders.base import (
    VIDEOTOOLBOX_PIX_FMT_ALIASES,
    BaseEncoderAdapter,
    EncoderCapabilities,
)
from avenc.errors import EncoderError
from avenc.models.encode_config import AppConfig, EncodeConfig
from avenc.models.environment import RuntimeEnvironment, SmokeTestResult
from avenc.services.ffmpeg import FFmpegService
from avenc.services.process_runner import ProcessRunner

MP4_FAMILY_EXTENSIONS = {"mp4", "m4v", "mov"}


class HevcVideoToolboxAdapter(BaseEncoderAdapter):
    name = "hevc_videotoolbox"
    codec_name = "hevc"
    quality_param_name = "quality"
    display_name = "HEVC VideoToolbox (QScale)"
    aliases = VIDEOTOOLBOX_PIX_FMT_ALIASES

    def __init__(
        self,
        config: AppConfig,
        ffmpeg: FFmpegService | None = None,
        *,
        smoke_workspace: Path | None = None,
    ) -> None:
        super().__init__(config, ffmpeg)
        self.apple_config = config.apple_silicon.hevc
        self._smoke_workspace = smoke_workspace

    def initial_quality(self) -> int:
        return self.apple_config.initial_quality

    def native_bounds(self) -> tuple[int, int]:
        return self.apple_config.min_quality, self.apple_config.max_quality

    def higher_native_is_higher_quality(self) -> bool:
        return True

    def quality_label(self) -> str:
        return f"quality={self.apple_config.initial_quality}"

    def raw_quality_args(self, quality_value: int | float) -> list[str]:
        # 当前 FFmpeg VideoToolbox 实现将 QScale 归一化后写入 kVTCompressionPropertyKey_Quality。
        # 若构建不支持 -q:v，detect_capabilities 会返回 videotoolbox_quality_mode_unavailable。
        return ["-q:v", self._format_quality(quality_value)]

    def container_specific_args(self, container_extension: str, config: EncodeConfig) -> list[str]:
        if container_extension in MP4_FAMILY_EXTENSIONS:
            tag = self.apple_config.tag_mp4
            if container_extension == "mov" or container_extension in {"mp4", "m4v"}:
                return ["-tag:v", tag]
        return []

    def _smoke_failure_code(self) -> str:
        return "videotoolbox_smoke_test_failed"

    def detect_capabilities(self, env: RuntimeEnvironment) -> EncoderCapabilities:
        caps = self._detect_common(env)
        if caps is not None:
            self._capabilities = caps
            return caps
        if not (env.is_macos and env.is_arm64):
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="not_apple_silicon",
                reason="hevc_videotoolbox 仅支持 macOS Apple Silicon（ARM64）",
            )
            self._capabilities = caps
            return caps
        if self.ffmpeg is None:
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="ffmpeg_missing",
                reason="FFmpeg 服务不可用",
            )
            self._capabilities = caps
            return caps
        help_obj = self.ffmpeg.encoder_help(self.name)
        if help_obj is None:
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="videotoolbox_unavailable",
                reason=f"无法读取 ffmpeg -h encoder={self.name} 的选项信息",
            )
            self._capabilities = caps
            return caps
        self._help = help_obj
        q_option = help_obj.options.get("q")
        if q_option is None or q_option.type not in {"int", "int64", "float", "double"}:
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="videotoolbox_quality_mode_unavailable",
                reason=(
                    "当前 FFmpeg 的 hevc_videotoolbox 未暴露 -q:v / QScale 质量选项；"
                    "按规范不会静默改用 CRF、平均码率或其他码控模式"
                ),
                options=sorted(help_obj.options),
                pixel_formats=list(help_obj.supported_pixel_formats),
                notes=["需要支持 QScale 质量模式的 FFmpeg 构建（macOS 12+ / FFmpeg 5+）。"],
            )
            self._capabilities = caps
            return caps
        try:
            self._validate_detected_options()
        except EncoderError as exc:
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code=exc.code,
                reason=exc.message,
                options=sorted(help_obj.options),
                pixel_formats=list(help_obj.supported_pixel_formats),
                notes=[exc.hint],
            )
            self._capabilities = caps
            return caps
        smoke = self._execute_smoke_with_cleanup(self.ffmpeg.runner)
        caps = EncoderCapabilities(
            encoder=self.name,
            available=smoke.ok,
            code="" if smoke.ok else smoke.code,
            reason="" if smoke.ok else smoke.message,
            options=sorted(help_obj.options),
            pixel_formats=list(help_obj.supported_pixel_formats),
            smoke_test=smoke,
            notes=[
                f"QScale option detected: -q <{q_option.type}>; -q:v 60 maps to roughly 0.60 "
                "VideoToolbox quality property in current FFmpeg implementations.",
                "This mapping is not a permanent cross-version guarantee; smoke test on the local "
                "FFmpeg build is authoritative.",
            ],
        )
        self._capabilities = caps
        return caps

    def _smoke_test_args(self, output_path: Path, pix_fmt: str) -> list[str]:
        args = [
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30:duration=2",
            "-an",
            "-sn",
            "-dn",
            "-c:v",
            self.name,
            *self.raw_quality_args(self.initial_quality()),
            "-pix_fmt",
            pix_fmt,
            "-frames:v",
            "60",
            str(output_path),
        ]
        return args

    def _execute_smoke_with_cleanup(self, runner: ProcessRunner) -> SmokeTestResult:
        if self._smoke_workspace is not None:
            return self.smoke_test(runner, self._smoke_workspace)
        with tempfile.TemporaryDirectory(prefix="avenc_smoke_") as tmp:
            return self.smoke_test(runner, Path(tmp))
