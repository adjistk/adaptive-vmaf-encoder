"""Windows NVIDIA HEVC NVENC 编码器适配器。"""

from __future__ import annotations

import tempfile
from pathlib import Path

from avenc.encoders.base import (
    NVENC_PIX_FMT_ALIASES,
    BaseEncoderAdapter,
    EncoderCapabilities,
)
from avenc.errors import EncoderError
from avenc.models.encode_config import AppConfig
from avenc.models.environment import RuntimeEnvironment, SmokeTestResult
from avenc.services.ffmpeg import FFmpegService
from avenc.services.process_runner import ProcessRunner


class HevcNvencAdapter(BaseEncoderAdapter):
    name = "hevc_nvenc"
    codec_name = "hevc"
    quality_param_name = "cq"
    display_name = "HEVC NVENC (CQ)"
    aliases = NVENC_PIX_FMT_ALIASES

    def __init__(
        self,
        config: AppConfig,
        ffmpeg: FFmpegService | None = None,
        *,
        smoke_workspace: Path | None = None,
    ) -> None:
        super().__init__(config, ffmpeg)
        self.hevc_config = config.nvidia.hevc
        self._smoke_workspace = smoke_workspace

    def initial_quality(self) -> int:
        return self.hevc_config.initial_cq

    def native_bounds(self) -> tuple[int, int]:
        return self.hevc_config.min_cq, self.hevc_config.max_cq

    def higher_native_is_higher_quality(self) -> bool:
        return False

    def quality_label(self) -> str:
        return f"cq={self.hevc_config.initial_cq}"

    def option_flags_for_validation(self) -> dict[str, str | None]:
        cfg = self.hevc_config
        aq_enabled = cfg.spatial_aq or cfg.temporal_aq
        return {
            "preset": cfg.preset,
            "tune": cfg.tune,
            "rc": cfg.rc,
            "multipass": cfg.multipass,
            "spatial-aq": "1" if cfg.spatial_aq else None,
            "temporal-aq": "1" if cfg.temporal_aq else None,
            "aq-strength": str(cfg.aq_strength) if aq_enabled else None,
            "rc-lookahead": str(cfg.rc_lookahead) if cfg.rc_lookahead is not None else None,
        }

    def raw_quality_args(self, quality_value: int | float) -> list[str]:
        cfg = self.hevc_config
        args = [
            "-preset",
            cfg.preset,
            "-tune",
            cfg.tune,
            "-rc",
            cfg.rc,
            "-cq",
            self._format_quality(quality_value),
            "-b:v",
            "0",
            "-multipass",
            cfg.multipass,
        ]
        if cfg.spatial_aq:
            args += ["-spatial-aq", "1"]
        if cfg.temporal_aq:
            args += ["-temporal-aq", "1"]
        if cfg.spatial_aq or cfg.temporal_aq:
            args += ["-aq-strength", str(cfg.aq_strength)]
        if cfg.rc_lookahead is not None:
            args += ["-rc-lookahead", str(cfg.rc_lookahead)]
        return args

    def _smoke_failure_code(self) -> str:
        return "nvenc_smoke_test_failed"

    def detect_capabilities(self, env: RuntimeEnvironment) -> EncoderCapabilities:
        caps = self._detect_common(env)
        if caps is not None:
            self._capabilities = caps
            return caps
        if not env.is_windows:
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="encoder_unavailable",
                reason="hevc_nvenc 仅在 Windows + NVIDIA GPU 上正式支持",
            )
            self._capabilities = caps
            return caps
        if not env.gpus:
            caps = EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="nvidia_gpu_unavailable",
                reason="未检测到 NVIDIA GPU（nvidia-smi 不可用或无设备）",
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
                code="encoder_unavailable",
                reason=f"无法读取 ffmpeg -h encoder={self.name} 的选项信息",
            )
            self._capabilities = caps
            return caps
        self._help = help_obj
        gpu_name = env.primary_gpu.name if env.primary_gpu else None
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
                gpu=gpu_name,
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
            gpu=gpu_name,
            notes=[f"config: preset={self.hevc_config.preset} tune={self.hevc_config.tune} rc={self.hevc_config.rc} multipass={self.hevc_config.multipass} aq={int(self.hevc_config.spatial_aq)}{int(self.hevc_config.temporal_aq)} lookahead={self.hevc_config.rc_lookahead}"],
        )
        self._capabilities = caps
        return caps

    def _execute_smoke_with_cleanup(self, runner: ProcessRunner) -> SmokeTestResult:
        if self._smoke_workspace is not None:
            return self.smoke_test(runner, self._smoke_workspace)
        with tempfile.TemporaryDirectory(prefix="avenc_smoke_") as tmp:
            return self.smoke_test(runner, Path(tmp))
