"""统一错误类型、错误码、退出码与处理建议。

所有模块抛出 ``AvencError``（或其子类），CLI 顶层统一捕获并转换为：
- 人类可读错误信息（stderr）
- ``--json`` 模式下的结构化错误对象（stdout）
- 确定性的非零退出码
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, NoReturn

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2
EXIT_ENVIRONMENT = 3
EXIT_UNSUPPORTED = 4
EXIT_INPUT = 5
EXIT_QUALITY_UNREACHABLE = 6
EXIT_SEARCH_UNSTABLE = 7
EXIT_INTERRUPTED = 8
EXIT_PARTIAL = 10


@dataclass(frozen=True)
class ErrorInfo:
    exit_code: int
    hint: str


# 每个错误码固定映射到退出码与处理建议；README 中的错误码表与此保持一致。
ERROR_REGISTRY: dict[str, ErrorInfo] = {
    # 配置 / 用法
    "config_invalid": ErrorInfo(EXIT_CONFIG, "检查 config.yaml 字段类型与取值范围，参考 config.example.yaml。"),
    "config_not_found": ErrorInfo(EXIT_CONFIG, "确认 --config 路径存在，或移除 --config 使用默认配置。"),
    "config_write_failed": ErrorInfo(EXIT_CONFIG, "检查配置目录权限。"),
    "invalid_argument": ErrorInfo(EXIT_CONFIG, "使用 avenc <command> --help 查看参数说明。"),
    "unsupported_platform": ErrorInfo(EXIT_UNSUPPORTED, "本项目第一版仅正式支持 Windows NVIDIA 与 macOS Apple Silicon ARM64。"),
    "full_vmaf_not_supported": ErrorInfo(EXIT_CONFIG, "第一版不支持全片 VMAF，请将 verification.full_vmaf 设为 false。"),
    "platform_detection_failed": ErrorInfo(EXIT_ENVIRONMENT, "检查系统信息与 platform 模块输出。"),
    # 环境 / FFmpeg
    "ffmpeg_missing": ErrorInfo(
        EXIT_ENVIRONMENT,
        "安装 FFmpeg 并确保 ffmpeg 在 PATH 中，或通过环境变量 AVENC_FFMPEG 指定绝对路径。",
    ),
    "ffprobe_missing": ErrorInfo(
        EXIT_ENVIRONMENT,
        "安装 FFprobe 并确保 ffprobe 在 PATH 中，或通过环境变量 AVENC_FFPROBE 指定绝对路径。",
    ),
    "ffmpeg_failed": ErrorInfo(EXIT_FAILURE, "查看 stderr 日志定位 FFmpeg 报错，必要时降低参数或检查输入文件。"),
    "ffprobe_failed": ErrorInfo(EXIT_INPUT, "确认输入为完整可读的媒体文件，并用 ffprobe 手动验证。"),
    "process_timeout": ErrorInfo(EXIT_FAILURE, "进程超时被终止；可调大 execution.process_timeout_seconds 或检查硬件卡死。"),
    "process_failed": ErrorInfo(EXIT_FAILURE, "查看进程 stderr 日志。"),
    "disk_space_insufficient": ErrorInfo(EXIT_FAILURE, "清理磁盘或修改输出目录；至少保留 execution.minimum_free_space_gb 的可用空间。"),
    "environment_check_failed": ErrorInfo(EXIT_ENVIRONMENT, "运行 avenc doctor 查看详细检测结果。"),
    # 编码器 / 硬件
    "encoder_unavailable": ErrorInfo(
        EXIT_UNSUPPORTED,
        "运行 avenc doctor 查看本机编码器能力；确认 FFmpeg 构建包含对应硬件编码器与可用 GPU。",
    ),
    "encoder_unsupported": ErrorInfo(EXIT_UNSUPPORTED, "当前平台只支持 hevc_nvenc / av1_nvenc（Windows NVIDIA）与 hevc_videotoolbox（macOS ARM64）。"),
    "encoder_not_configured": ErrorInfo(EXIT_CONFIG, "在平台配置中启用对应编码器（nvidia.enabled / apple_silicon.enabled）。"),
    "nvidia_gpu_unavailable": ErrorInfo(EXIT_UNSUPPORTED, "确认 NVIDIA 显卡、驱动与 nvidia-smi 可用。"),
    "nvenc_option_unsupported": ErrorInfo(
        EXIT_UNSUPPORTED,
        "当前 FFmpeg 构建的 NVENC 不支持配置中的编码选项；请升级 FFmpeg 或调整配置，程序不会静默删除选项。",
    ),
    "nvenc_preset_unsupported": ErrorInfo(EXIT_UNSUPPORTED, "当前 NVENC SDK 不支持该 preset，请改用 p1～p7 或升级驱动/FFmpeg。"),
    "nvenc_smoke_test_failed": ErrorInfo(EXIT_UNSUPPORTED, "NVENC 短片段编码测试失败，查看 stderr 与 GPU 驱动状态。"),
    "encoder_preflight_failed": ErrorInfo(
        EXIT_UNSUPPORTED,
        "目标像素格式 + 目标容器/tag 的短片段兼容性预检失败；请检查输入像素格式或改用兼容的容器/编码器配置。",
    ),
    "videotoolbox_unavailable": ErrorInfo(EXIT_UNSUPPORTED, "确认在 macOS Apple Silicon ARM64 上运行且 FFmpeg 构建包含 hevc_videotoolbox。"),
    "videotoolbox_quality_mode_unavailable": ErrorInfo(
        EXIT_UNSUPPORTED,
        "当前 FFmpeg 的 hevc_videotoolbox 不支持 -q:v / QScale 质量模式；按规范不会静默改用其他码控模式，请升级 FFmpeg。",
    ),
    "videotoolbox_smoke_test_failed": ErrorInfo(EXIT_UNSUPPORTED, "VideoToolbox 短片段编码测试失败，查看 stderr。"),
    "not_apple_silicon": ErrorInfo(EXIT_UNSUPPORTED, "hevc_videotoolbox 仅支持 macOS ARM64。"),
    "pixel_format_unsupported": ErrorInfo(EXIT_UNSUPPORTED, "源视频像素格式不在编码器明确支持的映射表中；请先转换输入或使用其他编码器。"),
    "unsupported_encoder_quality_combo": ErrorInfo(EXIT_CONFIG, "编码器名称与平台配置不匹配。"),
    "quality_parameter_out_of_bounds": ErrorInfo(EXIT_CONFIG, "质量参数超出该编码器允许的搜索边界。"),
    # 输入 / 输出
    "input_missing": ErrorInfo(EXIT_INPUT, "检查输入文件路径是否存在且可读。"),
    "input_invalid": ErrorInfo(EXIT_INPUT, "输入文件不是可处理的媒体文件，使用 ffprobe 检查。"),
    "no_video_stream": ErrorInfo(EXIT_INPUT, "输入文件不包含可处理的主视频流。"),
    "input_output_same": ErrorInfo(EXIT_CONFIG, "输出路径不能与输入路径相同，请指定不同的输出文件或目录。"),
    "output_exists": ErrorInfo(EXIT_CONFIG, "目标输出已存在；默认不覆盖。如需替换请显式使用 --overwrite。"),
    "output_missing": ErrorInfo(EXIT_FAILURE, "编码进程未产生输出文件；查看 FFmpeg stderr 日志。"),
    "output_empty": ErrorInfo(EXIT_FAILURE, "输出文件大小为 0；查看 FFmpeg stderr 日志。"),
    "output_not_probed": ErrorInfo(EXIT_FAILURE, "输出文件无法被 FFprobe 读取，判定为失败并保留临时文件用于诊断。"),
    "output_validation_failed": ErrorInfo(EXIT_FAILURE, "输出校验未通过，任务不会标记为成功；查看详细验证报告。"),
    "output_codec_mismatch": ErrorInfo(EXIT_FAILURE, "输出视频编码与请求的编码器不一致。"),
    "output_dimension_mismatch": ErrorInfo(EXIT_FAILURE, "输出分辨率与输入不一致。"),
    "output_duration_mismatch": ErrorInfo(EXIT_FAILURE, "输出时长与输入时长偏差超出允许范围。"),
    "output_stream_missing": ErrorInfo(EXIT_FAILURE, "输出中缺少策略要求保留的流。"),
    "decode_check_failed": ErrorInfo(EXIT_FAILURE, "输出文件基本解码检查失败，文件可能损坏。"),
    "stream_copy_incompatible": ErrorInfo(
        EXIT_INPUT,
        "目标容器无法复制某个流；可改用其他容器，或在配置中显式允许丢弃该流。",
    ),
    "container_incompatible": ErrorInfo(EXIT_INPUT, "目标容器与编码格式或流策略不兼容。"),
    "dolby_vision_unsupported": ErrorInfo(
        EXIT_INPUT,
        "检测到 Dolby Vision 输入；第一版不保证动态元数据保留。如已知情同意，可在配置中显式允许继续。",
    ),
    "color_metadata_changed": ErrorInfo(EXIT_FAILURE, "输出色彩元数据与输入不一致。"),
    "unsupported_container_tag": ErrorInfo(EXIT_CONFIG, "容器 tag 配置不受支持。"),
    # VMAF
    "vmaf_cpu_unavailable": ErrorInfo(
        EXIT_UNSUPPORTED,
        "当前 FFmpeg 构建未包含 libvmaf 滤镜；请使用启用 --enable-libvmaf 的 FFmpeg 构建。",
    ),
    "vmaf_cuda_unavailable": ErrorInfo(
        EXIT_UNSUPPORTED,
        "当前 FFmpeg 构建不包含 libvmaf_cuda 滤镜或 CUDA 能力不满足；可显式使用 --vmaf-backend cpu（需配置允许）。",
    ),
    "vmaf_cuda_pixel_format_unsupported": ErrorInfo(
        EXIT_UNSUPPORTED,
        "CUDA VMAF 不支持当前输入像素格式（如 10-bit 4:2:0）；按规范不会静默降位深，可显式指定 --vmaf-backend cpu。",
    ),
    "vmaf_backend_not_allowed": ErrorInfo(
        EXIT_CONFIG,
        "CUDA 后端被配置禁用（libvmaf_cuda=false）或未授权显式 CPU 回退；检查 vmaf.allow_explicit_cpu_on_windows 与 nvidia.acceleration.libvmaf_cuda。",
    ),
    "vmaf_backend_invalid": ErrorInfo(EXIT_CONFIG, "vmaf 后端只能是 auto、cuda 或 cpu。"),
    "vmaf_pixel_format_mismatch": ErrorInfo(
        EXIT_UNSUPPORTED,
        "参考与失真视频像素格式/位深不一致，且未授权转换；请保持相同格式或显式授权像素格式适配。",
    ),
    "vmaf_timeline_mismatch": ErrorInfo(EXIT_FAILURE, "参考与失真视频时间轴/帧率/分辨率不兼容，无法生成可信 VMAF 分数。"),
    "vmaf_frame_count_mismatch": ErrorInfo(EXIT_FAILURE, "参考与失真视频参与评分帧数不一致，拒绝生成分数。"),
    "vmaf_failed": ErrorInfo(EXIT_FAILURE, "VMAF 评估进程失败，查看 stderr 日志。"),
    "vmaf_json_invalid": ErrorInfo(EXIT_FAILURE, "VMAF 输出 JSON 缺失或无法解析。"),
    "vmaf_no_frames": ErrorInfo(EXIT_FAILURE, "VMAF 结果中没有逐帧分数。"),
    "vmaf_duration_mismatch": ErrorInfo(EXIT_UNSUPPORTED, "样本区间超出视频时长或时长不足。"),
    "vmaf_pixel_format_unsupported": ErrorInfo(EXIT_UNSUPPORTED, "当前 VMAF 后端不支持该像素格式（如不支持的位深/色度抽样）。"),
    "vmaf_option_unsupported": ErrorInfo(EXIT_UNSUPPORTED, "当前 libvmaf 滤镜不支持所需选项（如 n_subsample），不会静默忽略。"),
    "vmaf_smoke_test_failed": ErrorInfo(EXIT_UNSUPPORTED, "VMAF smoke test 失败，查看命令与 stderr 详情。"),
    "vmaf_conversion_not_authorized": ErrorInfo(EXIT_UNSUPPORTED, "VMAF 前置条件需要转换但未获显式授权（allow_implicit_pixel_depth_conversion=false）。"),
    # 搜索 / 质量
    "quality_target_unreachable": ErrorInfo(
        EXIT_QUALITY_UNREACHABLE,
        "在编码器质量参数边界内没有候选满足目标 VMAF/P5；可降低 target_vmaf 或使用 --allow-best-effort 显式接受最佳候选。",
    ),
    "search_unstable": ErrorInfo(
        EXIT_SEARCH_UNSTABLE,
        "搜索过程中质量响应非单调或波动异常，无法可靠确定参数；查看候选用例与报告。",
    ),
    "search_failed": ErrorInfo(EXIT_FAILURE, "搜索阶段失败，查看任务事件与日志。"),
    "no_candidates": ErrorInfo(EXIT_FAILURE, "没有任何候选完成评估。"),
    # 任务 / 存储
    "task_not_found": ErrorInfo(EXIT_INPUT, "使用 avenc history 查看存在的 task_id。"),
    "task_already_running": ErrorInfo(EXIT_FAILURE, "同一任务正在被其他进程执行；等待其结束或使用 avenc task show 查看状态。"),
    "lock_timeout": ErrorInfo(EXIT_FAILURE, "获取文件锁超时；稍后重试或检查是否有残留进程。"),
    "task_schema_unsupported": ErrorInfo(EXIT_FAILURE, "任务状态文件 schema 版本不受支持，不会静默重置；请升级程序或备份后处理。"),
    "task_state_invalid": ErrorInfo(EXIT_FAILURE, "任务状态转换非法，状态文件可能被外部修改。"),
    "internal_error": ErrorInfo(
        EXIT_FAILURE,
        "任务执行遇到未预期内部错误；查看 logs 目录中的 internal_error_<task_id>.log 后重试或反馈问题。",
    ),
    "state_write_failed": ErrorInfo(EXIT_FAILURE, "任务状态写入失败；检查磁盘空间与目录权限。"),
    "event_log_failed": ErrorInfo(EXIT_FAILURE, "事件日志写入失败；检查 state/events 目录权限与磁盘空间。"),
    "cache_invalid": ErrorInfo(EXIT_FAILURE, "缓存文件损坏或字段不完整，已忽略并重新计算。"),
    # 控制流
    "interrupted": ErrorInfo(EXIT_INTERRUPTED, "任务被中断，已保存 interrupted 状态；可使用 avenc resume 恢复。"),
    "cancelled": ErrorInfo(EXIT_FAILURE, "任务已取消。"),
}


class AvencError(Exception):
    """所有可预期错误的基类。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        info = ERROR_REGISTRY.get(code)
        self.hint = hint or (info.hint if info else "查看日志获取更多信息。")
        resolved_exit = exit_code if exit_code is not None else (info.exit_code if info else EXIT_FAILURE)
        self.exit_code = resolved_exit
        self.details: dict[str, Any] = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "exit_code": self.exit_code,
            "details": self.details,
        }


class ConfigError(AvencError):
    def __init__(self, message: str, *, code: str = "config_invalid", details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)


class EnvironmentError_(AvencError):
    """环境/外部程序错误（避免与内置 EnvironmentError 混淆）。"""


class EncoderError(AvencError):
    pass


class EvaluatorError(AvencError):
    pass


class OutputError(AvencError):
    pass


class InputError(AvencError):
    pass


class TaskError(AvencError):
    pass


class SearchError(AvencError):
    pass


class InterruptedTaskError(AvencError):
    def __init__(self, message: str = "任务被中断") -> None:
        super().__init__("interrupted", message)


def fail(code: str, message: str, *, hint: str | None = None, details: dict[str, Any] | None = None) -> NoReturn:
    raise AvencError(code, message, hint=hint, details=details)


@dataclass
class ErrorReport:
    """CLI 结构化错误输出。"""

    code: str
    message: str
    hint: str
    exit_code: int
    details: dict[str, Any] = field(default_factory=dict)
