"""编码器适配器公共接口与工具。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from avenc.errors import AvencError, EncoderError
from avenc.models.encode_config import AppConfig, EncodeConfig
from avenc.models.environment import RuntimeEnvironment, SmokeTestResult
from avenc.services.ffmpeg import EncoderHelp, FFmpegService, resolve_ffmpeg
from avenc.services.ffprobe import resolve_ffprobe
from avenc.services.process_runner import ProcessRunner

# 编码器支持像素格式别名映射（保持位深与色度抽样，只做编码器输入格式适配）。
NVENC_PIX_FMT_ALIASES: dict[str, str] = {
    "yuvj420p": "yuv420p",
    "yuvj422p": "yuv422p",
    "yuvj444p": "yuv444p",
    "yuv420p10le": "p010le",
    "yuv420p12le": "p012le",
    "yuv420p16le": "p016le",
}

VIDEOTOOLBOX_PIX_FMT_ALIASES: dict[str, str] = {
    "yuv420p": "nv12",
    "yuvj420p": "nv12",
    "yuv420p10le": "p010le",
    "yuv420p16le": "p016le",
}


class EncoderCapabilities(BaseModel):
    encoder: str
    available: bool = False
    code: str = ""
    reason: str = ""
    options: list[str] = Field(default_factory=list)
    pixel_formats: list[str] = Field(default_factory=list)
    smoke_test: SmokeTestResult | None = None
    notes: list[str] = Field(default_factory=list)
    gpu: str | None = None


class SearchBounds(BaseModel):
    param_name: str
    min_value: int
    max_value: int
    initial_value: int
    max_attempts: int = 8
    # False：原生值越大质量越低（NVENC CQ）；True：原生值越大质量越高（VideoToolbox QScale）
    higher_native_is_higher_quality: bool = True


@runtime_checkable
class EncoderAdapter(Protocol):
    name: str

    def detect_capabilities(self, env: RuntimeEnvironment) -> EncoderCapabilities: ...
    def validate_quality_parameter(self, value: int | float) -> None: ...
    def build_video_args(self, config: EncodeConfig, quality_value: int | float) -> list[str]: ...
    def quality_order(self, value: int | float) -> float: ...
    def get_search_bounds(self) -> SearchBounds: ...
    def smoke_test(self, runner: ProcessRunner, workspace: Path) -> SmokeTestResult: ...


class BaseEncoderAdapter:
    """编码器适配器公共实现。"""

    name: str = ""
    codec_name: str = ""
    quality_param_name: str = ""
    display_name: str = ""
    aliases: dict[str, str] = {}

    def __init__(self, config: AppConfig, ffmpeg: FFmpegService | None = None) -> None:
        self.config = config
        self.ffmpeg = ffmpeg
        self._help: EncoderHelp | None = None
        self._capabilities: EncoderCapabilities | None = None

    # ---- 由子类实现 ----
    def detect_capabilities(self, env: RuntimeEnvironment) -> EncoderCapabilities:
        raise EncoderError("encoder_unavailable", f"{self.name} 适配器未实现能力检测")

    def raw_quality_args(self, quality_value: int | float) -> list[str]:
        raise NotImplementedError

    def option_flags_for_validation(self) -> dict[str, str | None]:
        """返回 选项名 -> 配置值（None 表示禁用/不启用）。用于 ffmpeg -h encoder 检测。"""
        return {}

    def quality_label(self) -> str:
        return f"{self.quality_param_name}={self._format_quality(self.initial_quality())}"

    def initial_quality(self) -> int:
        raise NotImplementedError

    def native_bounds(self) -> tuple[int, int]:
        raise NotImplementedError

    def higher_native_is_higher_quality(self) -> bool:
        raise NotImplementedError

    def encoder_extra_required_options(self) -> list[str]:
        return []

    # ---- 通用工具 ----
    @staticmethod
    def _format_quality(value: int | float) -> str:
        return str(int(value)) if float(value).is_integer() else f"{value:g}"

    def quality_order(self, value: int | float) -> float:
        """统一质量排序坐标：数值越大代表质量越高。"""
        if self.higher_native_is_higher_quality():
            return float(value)
        return -float(value)

    def get_search_bounds(self) -> SearchBounds:
        lo, hi = self.native_bounds()
        return SearchBounds(
            param_name=self.quality_param_name,
            min_value=lo,
            max_value=hi,
            initial_value=self.initial_quality(),
            max_attempts=self.config.search.max_attempts,
            higher_native_is_higher_quality=self.higher_native_is_higher_quality(),
        )

    def validate_quality_parameter(self, value: int | float) -> None:
        lo, hi = self.native_bounds()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EncoderError(
                "quality_parameter_out_of_bounds",
                f"{self.name} 质量参数必须是数值，收到 {value!r}",
            )
        if float(value) != int(value):
            raise EncoderError(
                "quality_parameter_out_of_bounds",
                f"{self.name} 质量参数必须为整数，收到 {value!r}",
            )
        if not (lo <= float(value) <= hi):
            raise EncoderError(
                "quality_parameter_out_of_bounds",
                f"{self.name} 质量参数 {value} 超出允许范围 [{lo}, {hi}]",
                details={"min": lo, "max": hi, "value": value},
            )

    def map_pixel_format(self, source_pix_fmt: str, supported: list[str] | None = None) -> str:
        """将源像素格式映射为编码器明确支持的输入格式；不支持时明确报错。"""
        supported_list = supported if supported is not None else None
        if supported_list is not None:
            if source_pix_fmt in supported_list:
                return source_pix_fmt
            alias = self.aliases.get(source_pix_fmt)
            if alias and alias in supported_list:
                return alias
            raise EncoderError(
                "pixel_format_unsupported",
                f"{self.name} 不支持源像素格式 {source_pix_fmt}（显式支持列表：{', '.join(supported_list[:12])}...）",
                details={"source_pix_fmt": source_pix_fmt, "supported": supported_list},
            )
        alias = self.aliases.get(source_pix_fmt)
        return alias or source_pix_fmt

    def _validate_detected_options(self) -> None:
        if self._help is None:
            return
        missing: list[str] = []
        invalid: list[str] = []
        for option_name, value in self.option_flags_for_validation().items():
            if value is None:
                continue
            if option_name not in self._help.options:
                missing.append(option_name)
                continue
            opt = self._help.options[option_name]
            if opt.enum_values and isinstance(value, str) and value not in opt.enum_values:
                try:
                    if int(value) not in {int(v) for v in opt.enum_values.values() if _is_int(v)}:
                        invalid.append(f"{option_name}={value}")
                except ValueError:
                    invalid.append(f"{option_name}={value}")
                continue
            if (
                opt.min_value is not None
                and opt.max_value is not None
                and isinstance(value, str)
            ):
                try:
                    numeric = float(value)
                except ValueError:
                    continue
                if numeric < opt.min_value or numeric > opt.max_value:
                    invalid.append(
                        f"{option_name}={value}（允许范围 [{opt.min_value:g}, {opt.max_value:g}]）"
                    )
        if missing:
            raise EncoderError(
                "nvenc_option_unsupported",
                f"{self.name} 当前 FFmpeg 构建不支持配置选项：{', '.join(missing)}；程序不会静默删除这些选项",
                details={"missing_options": missing, "encoder": self.name},
            )
        if invalid:
            raise EncoderError(
                "nvenc_option_unsupported",
                f"{self.name} 当前编码器不支持配置值：{', '.join(invalid)}",
                details={"invalid_options": invalid, "encoder": self.name},
            )

    def build_video_args(self, config: EncodeConfig, quality_value: int | float) -> list[str]:
        self.validate_quality_parameter(quality_value)
        self._validate_detected_options()
        args = ["-c:v", self.name, *self.raw_quality_args(quality_value)]
        if config.pix_fmt:
            args += ["-pix_fmt", config.pix_fmt]
        container = (config.output_extension or "").lower()
        args += self.container_specific_args(container, config)
        return args

    def container_specific_args(self, container_extension: str, config: EncodeConfig) -> list[str]:
        return []

    # ---- 能力检测与 smoke test ----
    def _smoke_test_args(self, output_path: Path, pix_fmt: str) -> list[str]:
        return [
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

    def _run_smoke_encode(self, runner: ProcessRunner, workspace: Path) -> SmokeTestResult:
        executable = self.ffmpeg.executable if self.ffmpeg and self.ffmpeg.executable else resolve_ffmpeg()
        if not executable:
            return SmokeTestResult(ok=False, code="ffmpeg_missing", message="未找到 ffmpeg")
        ffmpeg_service = self.ffmpeg or FFmpegService(runner, executable)
        workspace.mkdir(parents=True, exist_ok=True)
        output_path = workspace / f"smoke_{self.name}.mkv"
        try:
            output_path.unlink(missing_ok=True)
        except OSError:
            pass
        supported = self._help.supported_pixel_formats if self._help else []
        try:
            pix_fmt = self.map_pixel_format("yuv420p", supported) if supported else "yuv420p"
        except EncoderError:
            pix_fmt = "yuv420p"
        command = [executable, *ffmpeg_service.build_base_args(), *self._smoke_test_args(output_path, pix_fmt)]
        started = time.monotonic()
        result = runner.run(command, timeout=90)
        elapsed = time.monotonic() - started
        if not result.ok:
            message = self._classify_smoke_failure(result.stderr_tail, result.returncode)
            return SmokeTestResult(
                ok=False,
                code=self._smoke_failure_code(),
                message=message,
                command=command,
                elapsed_seconds=elapsed,
                output_path=str(output_path),
                details={
                    "returncode": result.returncode,
                    "failure_category": result.failure_category,
                    "stderr_tail": result.stderr_tail[-2000:],
                },
            )
        if not output_path.exists() or output_path.stat().st_size <= 0:
            return SmokeTestResult(
                ok=False,
                code=self._smoke_failure_code(),
                message="smoke test 未产生有效输出文件",
                command=command,
                elapsed_seconds=elapsed,
                output_path=str(output_path),
            )
        # 使用 ffprobe 验证输出 codec（如果能找到 ffprobe）
        ffprobe_exe = resolve_ffprobe()
        codec_ok = True
        codec_detail = ""
        if ffprobe_exe:
            probe = runner.run(
                [
                    ffprobe_exe,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,pix_fmt",
                    "-of",
                    "default=noprint_wrappers=1",
                    str(output_path),
                ],
                timeout=30,
            )
            if not probe.ok:
                codec_ok = False
                codec_detail = probe.stderr_tail[-500:]
            else:
                fields = dict(
                    line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line
                )
                codec = fields.get("codec_name", "")
                codec_ok = codec == self.codec_name
                codec_detail = f"codec={codec} pix_fmt={fields.get('pix_fmt', '')}"
        if not codec_ok:
            return SmokeTestResult(
                ok=False,
                code=self._smoke_failure_code(),
                message=f"smoke test 输出 codec 不符合预期（期望 {self.codec_name}，实际 {codec_detail}）",
                command=command,
                elapsed_seconds=elapsed,
                output_path=str(output_path),
                details={"codec_detail": codec_detail},
            )
        return SmokeTestResult(
            ok=True,
            message=f"smoke test 成功（{elapsed:.2f}s，{codec_detail or '未执行 ffprobe 复核'}）",
            command=command,
            elapsed_seconds=elapsed,
            output_path=str(output_path),
            details={"output_bytes": output_path.stat().st_size, "codec_detail": codec_detail},
        )

    def _smoke_failure_code(self) -> str:
        return "encoder_smoke_test_failed"

    def _classify_smoke_failure(self, stderr_tail: str, returncode: int | None) -> str:
        lowered = stderr_tail.lower()
        if "out of memory" in lowered or "insufficient memory" in lowered:
            return "编码器显存/内存不足"
        if "not support" in lowered or "unsupported" in lowered or "no capable" in lowered:
            reason = "硬件或驱动不支持该编码器/参数"
        elif "cannot load" in lowered or "driver" in lowered:
            reason = "驱动或动态库加载失败"
        else:
            reason = "FFmpeg 返回非零退出码"
        return f"{reason}（returncode={returncode}）：{stderr_tail.strip().splitlines()[-1] if stderr_tail.strip() else '无 stderr'}"

    def smoke_test(self, runner: ProcessRunner, workspace: Path) -> SmokeTestResult:
        return self._run_smoke_encode(runner, workspace)

    def _detect_common(self, env: RuntimeEnvironment) -> EncoderCapabilities | None:
        if not env.ffmpeg_available:
            return EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="ffmpeg_missing",
                reason=env.ffmpeg_error or "FFmpeg 不可用",
            )
        if self.name not in env.ffmpeg_encoders:
            return EncoderCapabilities(
                encoder=self.name,
                available=False,
                code="encoder_unavailable",
                reason=f"当前 FFmpeg 构建不包含编码器 {self.name}",
            )
        return None


def _is_int(value: str) -> bool:
    try:
        int(value)
        return True
    except ValueError:
        return False


def build_smoke_encoder_help(options: dict[str, str]) -> EncoderHelp:
    """测试辅助：构造一个包含给定选项与像素格式的 EncoderHelp。"""
    from avenc.services.ffmpeg import CapabilityOption

    return EncoderHelp(
        name="test",
        supported_pixel_formats=["yuv420p", "p010le", "nv12", "yuv444p", "p016le"],
        options={key: CapabilityOption(name=key) for key in options},
    )


def encode_adapter_factory(
    encoder_name: str,
    config: AppConfig,
    ffmpeg: FFmpegService | None = None,
    *,
    smoke_workspace: Path | None = None,
) -> BaseEncoderAdapter:
    """按名称创建编码器适配器；未知编码器明确报错。"""
    from avenc.encoders.av1_nvenc import Av1NvencAdapter
    from avenc.encoders.hevc_nvenc import HevcNvencAdapter
    from avenc.encoders.hevc_videotoolbox import HevcVideoToolboxAdapter

    if encoder_name == "hevc_nvenc":
        return HevcNvencAdapter(config, ffmpeg, smoke_workspace=smoke_workspace)
    if encoder_name == "av1_nvenc":
        return Av1NvencAdapter(config, ffmpeg, smoke_workspace=smoke_workspace)
    if encoder_name == "hevc_videotoolbox":
        return HevcVideoToolboxAdapter(config, ffmpeg, smoke_workspace=smoke_workspace)
    raise AvencError(
        "encoder_unsupported",
        f"不支持的编码器：{encoder_name}",
        details={"encoder": encoder_name, "supported": ["hevc_nvenc", "av1_nvenc", "hevc_videotoolbox"]},
    )
