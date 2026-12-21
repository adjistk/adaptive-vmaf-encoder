"""CUDA libvmaf_cuda 评估器（Windows NVIDIA 默认后端）。"""

from __future__ import annotations

import threading
from typing import Literal

from avenc.errors import EvaluatorError
from avenc.evaluators.base import BaseVmafEvaluator, EvaluatorCapabilities, VmafRequest
from avenc.evaluators.libvmaf_cpu import escape_filter_value
from avenc.models.environment import RuntimeEnvironment
from avenc.models.media_info import MediaInfo
from avenc.models.quality_result import VmafResult
from avenc.services.ffmpeg import FFmpegService, FilterHelp
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

# 上游 CUDA VMAF 仅支持 YUV420P 与 YUV444P16；8-bit 4:2:0 是实际可用路径。
CUDA_SUPPORTED_SOURCE_PIX_FMTS: dict[str, str] = {
    "yuv420p": "yuv420p",
    "yuvj420p": "yuv420p",
    "nv12": "yuv420p",
    "yuv444p16le": "yuv444p16le",
}

# NVDEC（-hwaccel cuda）可硬件解码的常见 codec；FFV1 等无损参考样本不在其中，
# 必须走软件解码 + hwupload_cuda 才能进入 CUDA frames。
NVDEC_SUPPORTED_CODECS: frozenset[str] = frozenset(
    {
        "h264",
        "hevc",
        "av1",
        "vp8",
        "vp9",
        "mpeg2video",
        "mpeg1video",
        "vc1",
    }
)


class LibVmafCudaEvaluator(BaseVmafEvaluator):
    backend = "cuda"
    name = "libvmaf_cuda"
    filter_name = "libvmaf_cuda"
    supported_pixel_formats = list(CUDA_SUPPORTED_SOURCE_PIX_FMTS) + [
        "yuv420p10le",
        "yuv420p12le",
        "yuv420p16le",
        "yuv422p",
        "yuv444p",
        "yuv444p10le",
        "p010le",
    ]

    use_nvdec: bool = True
    use_scale_cuda: bool = True
    scale_npp: Literal["auto"] | bool = "auto"
    _scale_filter: str | None = None

    def __init__(
        self,
        runner: ProcessRunner,
        ffmpeg: FFmpegService | None = None,
        ffprobe: FFprobeService | None = None,
        *,
        allow_pixel_format_conversion: bool = False,
        threads: int = 0,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
        use_nvdec: bool = True,
        use_scale_cuda: bool = True,
        scale_npp: Literal["auto"] | bool = "auto",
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
        self.use_nvdec = use_nvdec
        self.use_scale_cuda = use_scale_cuda
        self.scale_npp = scale_npp
        self._scale_filter: str | None = None
        self._filter_help: FilterHelp | None = None
        self._conversion_notice: str | None = None
        self._active_request: VmafRequest | None = None

    def _input_uses_nvdec(self, info: MediaInfo | None) -> bool:
        """该输入是否走 NVDEC；未探测或 NVDEC 不支持的 codec（如 FFV1）走软件解码上传。"""
        if not self.use_nvdec:
            return False
        if info is None or info.primary_video is None:
            return True
        return info.primary_video.codec_name.lower() in NVDEC_SUPPORTED_CODECS

    def _decode_summary(self, request: VmafRequest | None) -> str:
        if request is None:
            return "nvdec (cuda hwaccel)" if self.use_nvdec else "software decode + hwupload_cuda"
        dist_nvdec = self._input_uses_nvdec(request.distorted_info)
        ref_nvdec = self._input_uses_nvdec(request.reference_info)
        if dist_nvdec and ref_nvdec:
            return "nvdec (cuda hwaccel)"
        if not dist_nvdec and not ref_nvdec:
            return "software decode + hwupload_cuda"
        dist_desc = "nvdec" if dist_nvdec else "software decode + hwupload_cuda"
        ref_desc = "nvdec" if ref_nvdec else "software decode + hwupload_cuda"
        return f"mixed (distorted: {dist_desc}; reference: {ref_desc})"

    def decoder_name(self) -> str:
        return self._decode_summary(getattr(self, "_active_request", None))

    def _target_cuda_format(self, distorted: MediaInfo, reference: MediaInfo) -> str:
        dist_video = distorted.primary_video
        ref_video = reference.primary_video
        if dist_video is None or ref_video is None:
            raise EvaluatorError("vmaf_timeline_mismatch", "参考或失真视频缺少主视频流")
        dist_fmt = dist_video.pix_fmt
        ref_fmt = ref_video.pix_fmt
        if dist_fmt != ref_fmt:
            if not self.allow_pixel_format_conversion:
                raise EvaluatorError(
                    "vmaf_pixel_format_mismatch",
                    f"像素格式不一致：失真 {dist_fmt}，参考 {ref_fmt}；未授权转换",
                )
            # 已显式授权时以失真格式为准决定目标格式
        target = CUDA_SUPPORTED_SOURCE_PIX_FMTS.get(dist_fmt)
        if target is not None and (dist_fmt == ref_fmt or self.allow_pixel_format_conversion):
            if target != dist_fmt:
                self._conversion_notice = (
                    f"像素格式 {dist_fmt} 映射到 CUDA VMAF 输入格式 {target}（位深与分辨率保持不变）"
                )
            return target
        if self.allow_pixel_format_conversion:
            # 仅当配置显式授权时，才允许将不兼容格式转为 yuv420p（9/10-bit 降位深会被记录到结果 notes）。
            self._conversion_notice = (
                f"因 allow_implicit_pixel_depth_conversion=true，源像素格式 {dist_fmt} 被显式转换为 yuv420p 送入 CUDA VMAF"
            )
            return "yuv420p"
        raise EvaluatorError(
            "vmaf_cuda_pixel_format_unsupported",
            f"libvmaf_cuda 不支持源像素格式 {dist_fmt}（仅支持 YUV420P 8-bit 与 YUV444P16）；"
            "按规范不会静默降位深，可显式指定 --vmaf-backend cpu",
            details={"pix_fmt": dist_fmt, "supported": list(CUDA_SUPPORTED_SOURCE_PIX_FMTS)},
        )

    def validate_backend_pixel_format(self, distorted: MediaInfo, reference: MediaInfo) -> str | None:
        return self._target_cuda_format(distorted, reference)

    def build_input_args(self, request: VmafRequest, pix_fmt_cuda: str | None = None) -> list[str]:
        args: list[str] = []
        if self._input_uses_nvdec(request.distorted_info):
            args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        args += ["-i", request.distorted_path]
        if self._input_uses_nvdec(request.reference_info):
            args += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        args += ["-i", request.reference_path]
        return args

    def _choose_scale_filter(self, available_filters: set[str]) -> tuple[str | None, str | None]:
        """按配置与 FFmpeg 可用滤镜选择 CUDA 格式适配滤镜，返回 (滤镜名, 不可用原因)。"""
        if self.scale_npp is True:
            if "scale_npp" not in available_filters:
                return None, "nvidia.acceleration.scale_npp=true，但当前 FFmpeg 不包含 scale_npp 滤镜"
            return "scale_npp", None
        if self.scale_npp == "auto":
            if self.use_scale_cuda and "scale_cuda" in available_filters:
                return "scale_cuda", None
            if "scale_npp" in available_filters:
                return "scale_npp", None
            return None, "FFmpeg 缺少 scale_cuda 与 scale_npp 滤镜，无法完成 CUDA frames 格式适配"
        if self.use_scale_cuda and "scale_cuda" in available_filters:
            return "scale_cuda", None
        return None, "scale_cuda 与 scale_npp 均未启用或不可用，无法完成 CUDA frames 格式适配"

    def _resolve_scale_filter(self) -> str:
        if self._scale_filter:
            return self._scale_filter
        chosen, reason = self._choose_scale_filter(set(self.ffmpeg.list_filters()))
        if chosen is None:
            raise EvaluatorError("vmaf_cuda_unavailable", reason or "无法选择 CUDA 缩放滤镜")
        self._scale_filter = chosen
        return chosen

    def build_filtergraph(self, request: VmafRequest, log_filename: str, pix_fmt_cuda: str | None = None) -> str:
        target_fmt = pix_fmt_cuda or "yuv420p"
        scale_filter = self._scale_filter or self._resolve_scale_filter()
        supported_options = set(self._filter_help.options) if self._filter_help else set()
        options = [f"model={escape_filter_value(request.model)}"]
        if "n_subsample" in supported_options or not supported_options:
            options.append(f"n_subsample={request.n_subsample}")
        elif request.n_subsample > 1:
            raise EvaluatorError(
                "vmaf_option_unsupported",
                "当前 libvmaf_cuda 滤镜不支持 n_subsample 选项，不会静默忽略帧抽样设置",
                details={"supported_options": sorted(supported_options)},
            )
        options.append(f"log_path={escape_filter_value(log_filename)}")
        options.append("log_fmt=json")
        if "n_threads" in supported_options and request.threads and request.threads > 0:
            options.append(f"n_threads={request.threads}")
        opt_str = ":".join(options)
        scale_expr = f"{scale_filter}=format={target_fmt}"
        # 按输入实际解码路径决定是否需要 hwupload_cuda：NVDEC 输入已是 CUDA frames，
        # 软件解码输入（如 FFV1 无损参考样本）必须先上传为 CUDA frames 再做格式适配。
        dist_upload = "" if self._input_uses_nvdec(request.distorted_info) else "hwupload_cuda,"
        ref_upload = "" if self._input_uses_nvdec(request.reference_info) else "hwupload_cuda,"
        dist_chain = f"[0:v]setpts=PTS-STARTPTS,{dist_upload}{scale_expr}[d];"
        ref_chain = f"[1:v]setpts=PTS-STARTPTS,{ref_upload}{scale_expr}[r];"
        return f"{dist_chain}{ref_chain}[d][r]libvmaf_cuda={opt_str}"

    def detect_capabilities(self, env: RuntimeEnvironment) -> EvaluatorCapabilities:
        notes: list[str] = []
        if not env.ffmpeg_available:
            return EvaluatorCapabilities(
                backend="cuda",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="ffmpeg_missing",
                reason=env.ffmpeg_error or "FFmpeg 不可用",
                supported_pixel_formats=list(CUDA_SUPPORTED_SOURCE_PIX_FMTS),
            )
        reasons: list[str] = []
        if not env.is_windows:
            reasons.append("CUDA VMAF 仅在 Windows NVIDIA 平台正式支持")
        if not env.gpus:
            reasons.append("未检测到 NVIDIA GPU")
        if "cuda" not in env.ffmpeg_hwaccels:
            reasons.append("FFmpeg 未提供 cuda hwaccel")
        if "libvmaf_cuda" not in env.ffmpeg_filters:
            reasons.append("当前 FFmpeg 构建不包含 libvmaf_cuda 滤镜（需要 --enable-libvmaf 与 CUDA 支持的 FFmpeg 构建）")
        if reasons:
            return EvaluatorCapabilities(
                backend="cuda",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="vmaf_cuda_unavailable",
                reason="；".join(reasons),
                supported_pixel_formats=list(CUDA_SUPPORTED_SOURCE_PIX_FMTS),
                notes=["不满足条件时按策略明确失败；用户可显式使用 --vmaf-backend cpu（需配置允许）。"],
            )
        filter_help = self.ffmpeg.filter_help("libvmaf_cuda")
        if filter_help is None or "log_path" not in filter_help.options or "log_fmt" not in filter_help.options:
            return EvaluatorCapabilities(
                backend="cuda",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="vmaf_cuda_unavailable",
                reason="libvmaf_cuda 滤镜缺少 log_path / log_fmt 选项",
                supported_pixel_formats=list(CUDA_SUPPORTED_SOURCE_PIX_FMTS),
            )
        self._filter_help = filter_help
        chosen_scale, scale_reason = self._choose_scale_filter(set(env.ffmpeg_filters))
        if chosen_scale is None:
            return EvaluatorCapabilities(
                backend="cuda",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="vmaf_cuda_unavailable",
                reason=scale_reason or "无法选择 CUDA 缩放滤镜",
                supported_pixel_formats=list(CUDA_SUPPORTED_SOURCE_PIX_FMTS),
            )
        if "hwupload_cuda" not in env.ffmpeg_filters:
            reason = (
                "CUDA VMAF 需要 hwupload_cuda 滤镜：NVDEC 不支持的输入（例如 FFV1 无损参考样本）"
                "必须经软件解码后上传为 CUDA frames，但当前 FFmpeg 不包含该滤镜"
            )
            return EvaluatorCapabilities(
                backend="cuda",
                name=self.name,
                filter_name=self.filter_name,
                available=False,
                code="vmaf_cuda_unavailable",
                reason=reason,
                supported_pixel_formats=list(CUDA_SUPPORTED_SOURCE_PIX_FMTS),
            )
        self._scale_filter = chosen_scale
        notes.append(
            f"libvmaf_cuda requires CUDA frames (NVDEC for hardware-decodable codecs; "
            f"software decode + hwupload_cuda for others such as FFV1 -> {chosen_scale} -> libvmaf_cuda); "
            "upstream supports YUV420P and YUV444P16."
        )
        notes.append("10-bit 4:2:0 inputs are rejected with vmaf_cuda_pixel_format_unsupported unless conversion is explicitly authorized.")
        if "n_subsample" not in filter_help.options:
            notes.append("This filter build does not expose n_subsample; requests with n_subsample>1 will fail with vmaf_option_unsupported.")
        caps = self.detect_with_smoke(available=True, code="", reason="", notes=notes)
        caps.supported_pixel_formats = list(CUDA_SUPPORTED_SOURCE_PIX_FMTS)
        return caps

    def evaluate(self, request: VmafRequest) -> VmafResult:
        self._conversion_notice = None
        self._active_request = request
        if self._filter_help is None:
            self._filter_help = self.ffmpeg.filter_help(self.filter_name)
        try:
            result = super().evaluate(request)
        finally:
            self._active_request = None
        if self._conversion_notice:
            result.notes.append(self._conversion_notice)
        return result
