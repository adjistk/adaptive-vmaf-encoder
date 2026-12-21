"""CPU libvmaf 评估器（macOS 默认后端，Windows 可通过 --vmaf-backend cpu 显式指定）。"""

from __future__ import annotations

import threading

from avenc.errors import EvaluatorError
from avenc.evaluators.base import BaseVmafEvaluator, EvaluatorCapabilities, VmafRequest
from avenc.models.environment import RuntimeEnvironment
from avenc.models.quality_result import VmafResult
from avenc.services.ffmpeg import FFmpegService, FilterHelp
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner


def escape_filter_value(value: str) -> str:
    """转义 FFmpeg 滤镜选项值中的特殊字符。"""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")
    return escaped


class LibVmafCpuEvaluator(BaseVmafEvaluator):
    backend = "cpu"
    name = "libvmaf_cpu"
    filter_name = "libvmaf"
    supported_pixel_formats = [
        "yuv420p",
        "yuv422p",
        "yuv444p",
        "yuv420p10le",
        "yuv422p10le",
        "yuv444p10le",
        "yuv420p12le",
        "yuv422p12le",
        "yuv444p12le",
        "yuv420p16le",
        "yuv422p16le",
        "yuv444p16le",
        "gray",
        "gray10le",
        "gray12le",
        "gray16le",
    ]

    def __init__(
        self,
        runner: ProcessRunner,
        ffmpeg: FFmpegService | None = None,
        ffprobe: FFprobeService | None = None,
        *,
        allow_pixel_format_conversion: bool = False,
        threads: int = 0,
        timeout: float | None = None,
        try_videotoolbox_decode: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> None:
        super().__init__(
            runner,
            ffmpeg,
            ffprobe,
            allow_pixel_format_conversion=allow_pixel_format_conversion,
            threads=threads,
            timeout=timeout,
            cancel_event=cancel_event,
        )
        self.try_videotoolbox_decode = try_videotoolbox_decode
        self._use_videotoolbox_decode = False
        self._filter_help: FilterHelp | None = None

    def decoder_name(self) -> str:
        if self._use_videotoolbox_decode:
            return "videotoolbox (hwaccel)"
        return "software"

    def build_input_args(self, request: VmafRequest, pix_fmt_cuda: str | None = None) -> list[str]:
        args: list[str] = []
        if self._use_videotoolbox_decode:
            args += ["-hwaccel", "videotoolbox"]
        args += ["-i", request.distorted_path]
        if self._use_videotoolbox_decode:
            args += ["-hwaccel", "videotoolbox"]
        args += ["-i", request.reference_path]
        return args

    def build_filtergraph(self, request: VmafRequest, log_filename: str, pix_fmt_cuda: str | None = None) -> str:
        options = [
            f"model={escape_filter_value(request.model)}",
            f"n_subsample={request.n_subsample}",
            f"log_path={escape_filter_value(log_filename)}",
            "log_fmt=json",
        ]
        if request.threads and request.threads > 0:
            options.append(f"n_threads={request.threads}")
        opt_str = ":".join(options)
        return (
            f"[0:v]setpts=PTS-STARTPTS[d];"
            f"[1:v]setpts=PTS-STARTPTS[r];"
            f"[d][r]libvmaf={opt_str}"
        )

    def detect_capabilities(self, env: RuntimeEnvironment) -> EvaluatorCapabilities:
        if not env.ffmpeg_available:
            return EvaluatorCapabilities(
                backend="cpu",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="ffmpeg_missing",
                reason=env.ffmpeg_error or "FFmpeg 不可用",
                supported_pixel_formats=list(self.supported_pixel_formats),
            )
        if "libvmaf" not in env.ffmpeg_filters:
            return EvaluatorCapabilities(
                backend="cpu",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="vmaf_cpu_unavailable",
                reason="当前 FFmpeg 构建不包含 libvmaf 滤镜",
                supported_pixel_formats=list(self.supported_pixel_formats),
            )
        filter_help = self.ffmpeg.filter_help("libvmaf")
        if filter_help is None or "log_path" not in filter_help.options or "log_fmt" not in filter_help.options:
            return EvaluatorCapabilities(
                backend="cpu",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="vmaf_cpu_unavailable",
                reason="libvmaf 滤镜缺少 log_path / log_fmt 选项",
                supported_pixel_formats=list(self.supported_pixel_formats),
            )
        notes = ["CPU libvmaf evaluation; VMAF model = version=vmaf_v0.6.1 by default."]
        self._filter_help = filter_help
        if "n_subsample" not in filter_help.options:
            notes.append(
                "This libvmaf build does not expose n_subsample; requests with n_subsample>1 will fail with vmaf_option_unsupported."
            )
        if env.is_macos:
            notes.append(
                "On macOS, encoding uses VideoToolbox; VMAF quality computation runs on CPU. "
                "Decode may attempt VideoToolbox and will record any software fallback."
            )
        caps = self.detect_with_smoke(available=True, code="", reason="", notes=notes)
        return caps

    def _validate_supported_options(self, request: VmafRequest) -> None:
        if self._filter_help is None:
            self._filter_help = self.ffmpeg.filter_help(self.filter_name)
        if self._filter_help is None:
            return
        options = self._filter_help.options
        if request.n_subsample > 1 and "n_subsample" not in options:
            raise EvaluatorError(
                "vmaf_option_unsupported",
                "当前 libvmaf 滤镜不支持 n_subsample 选项，不会静默忽略帧抽样设置",
                details={"supported_options": sorted(options)},
            )
        if request.threads and request.threads > 0 and "n_threads" not in options:
            raise EvaluatorError(
                "vmaf_option_unsupported",
                "当前 libvmaf 滤镜不支持 n_threads 选项，不会静默忽略线程设置",
                details={"supported_options": sorted(options)},
            )

    _VIDEOTOOLBOX_DECODE_ERROR_TOKENS = (
        "videotoolbox",
        "hwaccel",
        "error while decoding",
        "could not open codec",
        "failed to decode",
        "no decoder",
        "decoder not found",
        "failed to setup",
    )

    def _is_videotoolbox_decode_failure(self, exc: EvaluatorError) -> bool:
        """只有进程级 vmaf_failed 且 stderr 指向硬件解码失败时才允许回退软件解码。

        校验类错误（像素格式不一致、时间轴/帧数不匹配、选项不支持等）必须原样抛出，
        不能被“换软件解码重试”掩盖。
        """
        if exc.code != "vmaf_failed":
            return False
        stderr = str((exc.details or {}).get("stderr_tail", "")).lower()
        return any(token in stderr for token in self._VIDEOTOOLBOX_DECODE_ERROR_TOKENS)

    def evaluate(self, request: VmafRequest) -> VmafResult:
        self._validate_supported_options(request)
        if not self.try_videotoolbox_decode:
            return super().evaluate(request)
        # macOS 优先尝试 VideoToolbox 解码；仅硬件解码失败时显式回退到软件解码并记录实际解码器。
        self._use_videotoolbox_decode = True
        try:
            return super().evaluate(request)
        except EvaluatorError as exc:
            self._use_videotoolbox_decode = False
            if not self._is_videotoolbox_decode_failure(exc):
                raise
            result = super().evaluate(request)
            result.decoder = "software (videotoolbox decode failed; explicit fallback)"
            result.notes.append(
                "VideoToolbox hardware decode failed; fell back to software decode. Actual decoder: software."
            )
            return result
        finally:
            self._use_videotoolbox_decode = False
