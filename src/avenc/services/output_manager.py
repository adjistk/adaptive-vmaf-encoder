"""输出路径、流映射策略、临时输出、输出验证与原子提交。"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from avenc.errors import AvencError, InputError, OutputError
from avenc.models.encode_config import AppConfig, EncodeConfig
from avenc.models.media_info import MediaInfo, StreamPolicyResult
from avenc.services.ffmpeg import FFmpegService
from avenc.services.process_runner import ProcessRunner


@dataclass(frozen=True)
class ContainerSpec:
    extension: str
    muxer: str
    format_name: str
    mp4_family: bool
    supports_attachments: bool
    supports_data: bool
    copyable_subtitles: frozenset[str] | None  # None 表示全部可复制
    allowed_video_codecs: frozenset[str] | None = None


CONTAINERS: dict[str, ContainerSpec] = {
    "mkv": ContainerSpec(
        extension="mkv",
        muxer="matroska",
        format_name="matroska",
        mp4_family=False,
        supports_attachments=True,
        supports_data=True,
        copyable_subtitles=None,
    ),
    "mp4": ContainerSpec(
        extension="mp4",
        muxer="mp4",
        format_name="mp4",
        mp4_family=True,
        supports_attachments=False,
        supports_data=False,
        copyable_subtitles=frozenset({"mov_text"}),
    ),
    "m4v": ContainerSpec(
        extension="m4v",
        muxer="mp4",
        format_name="mp4",
        mp4_family=True,
        supports_attachments=False,
        supports_data=False,
        copyable_subtitles=frozenset({"mov_text"}),
    ),
    "mov": ContainerSpec(
        extension="mov",
        muxer="mov",
        format_name="mov",
        mp4_family=True,
        supports_attachments=False,
        supports_data=False,
        copyable_subtitles=frozenset({"mov_text"}),
    ),
}

SUPPORTED_OUTPUT_EXTENSIONS = tuple(CONTAINERS)


def infer_container(output_path: Path) -> ContainerSpec:
    ext = output_path.suffix.lstrip(".").lower()
    spec = CONTAINERS.get(ext)
    if spec is None:
        raise OutputError(
            "container_incompatible",
            f"不支持的输出容器扩展名：.{ext or '(无)'}；支持：{', '.join(SUPPORTED_OUTPUT_EXTENSIONS)}",
            details={"output_path": str(output_path), "supported": list(SUPPORTED_OUTPUT_EXTENSIONS)},
        )
    return spec


def resolve_output_path(
    input_path: Path,
    *,
    output: Path | None,
    output_dir: Path | None,
    overwrite: bool,
    check_overwrite: bool = True,
    create_parents: bool = True,
) -> Path:
    """解析最终输出路径并执行输入/输出安全校验（不覆盖输入文件）。

    ``create_parents=False`` 用于 --dry-run：只解析路径，不创建任何目录。
    """
    input_resolved = input_path.resolve()
    if output is not None:
        candidate = Path(output)
        if candidate.exists() and candidate.is_dir():
            final = candidate / f"{input_resolved.stem}.avenc{input_resolved.suffix or '.mkv'}"
        elif candidate.suffix == "":
            final = candidate / f"{input_resolved.stem}.avenc{input_resolved.suffix or '.mkv'}"
        else:
            final = candidate
    elif output_dir is not None:
        final = Path(output_dir) / f"{input_resolved.stem}.avenc{input_resolved.suffix or '.mkv'}"
    else:
        final = input_resolved.with_name(f"{input_resolved.stem}.avenc{input_resolved.suffix or '.mkv'}")
    final = final.resolve()
    if os.path.normcase(str(final)) == os.path.normcase(str(input_resolved)):
        raise OutputError(
            "input_output_same",
            "输出路径不能与输入路径相同",
            details={"input": str(input_resolved), "output": str(final)},
        )
    if check_overwrite and final.exists() and not overwrite:
        raise OutputError(
            "output_exists",
            f"目标输出已存在且未指定 --overwrite：{final}",
            details={"output": str(final)},
        )
    if create_parents and not final.parent.exists():
        final.parent.mkdir(parents=True, exist_ok=True)
    infer_container(final)
    return final


def temp_output_path(final_path: Path, task_id: str) -> Path:
    """临时输出与最终输出位于同一目录（同一文件系统），且保留容器扩展名。"""
    return final_path.with_name(f"{final_path.stem}.partial.{task_id}{final_path.suffix}")


def backup_output_path(final_path: Path, task_id: str) -> Path:
    return final_path.with_name(f"{final_path.stem}.backup.{task_id}{final_path.suffix}")


def check_disk_space(output_path: Path, minimum_free_space_gb: float) -> None:
    if minimum_free_space_gb <= 0:
        return
    target_dir = output_path.parent if output_path.parent.exists() else output_path.parent.parent
    try:
        usage = shutil.disk_usage(target_dir)
    except OSError:
        return
    required = int(minimum_free_space_gb * 1024 * 1024 * 1024)
    if usage.free < required:
        raise AvencError(
            "disk_space_insufficient",
            f"输出目录可用空间不足：需要至少 {minimum_free_space_gb:.2f} GB，可用 {usage.free / (1024**3):.2f} GB",
            details={"free_bytes": usage.free, "required_bytes": required, "directory": str(target_dir)},
        )


def validate_dolby_vision(input_info: MediaInfo, config: AppConfig) -> list[str]:
    """Dolby Vision 输入：默认拒绝；显式允许时返回 warning。"""
    warnings: list[str] = []
    if not input_info.has_dolby_vision:
        return warnings
    if not config.streams.allow_dolby_vision:
        raise InputError(
            "dolby_vision_unsupported",
            "检测到 Dolby Vision 输入；第一版不保证 Dolby Vision 动态元数据完整保留",
            details={"input": input_info.path, "policy": "streams.allow_dolby_vision=false"},
        )
    warnings.append(
        "检测到 Dolby Vision 输入：已按 streams.allow_dolby_vision=true 知情继续，第一版不保证动态元数据完整保留。"
    )
    return warnings


def _describe_stream(index: int, kind: str, codec: str) -> dict[str, Any]:
    return {"index": index, "type": kind, "codec": codec}


def build_stream_policy(
    input_info: MediaInfo,
    container: ContainerSpec,
    config: AppConfig,
) -> StreamPolicyResult:
    """按流类型构建保留策略；不兼容流默认使任务失败（或按显式配置丢弃并记录）。"""
    primary = input_info.primary_video
    if primary is None:
        raise InputError("no_video_stream", f"输入文件不包含可处理的主视频流：{input_info.path}")
    policy = config.streams.unsupported_stream_policy
    result = StreamPolicyResult(container=container.extension, muxer=container.muxer)
    result.primary_video_index = primary.index
    result.encoded_video_index = primary.index
    result.kept_video_indices.append(primary.index)
    maps: list[str] = ["-map", f"0:{primary.index}"]
    codec_args: list[str] = []
    disposition_args: list[str] = []

    def handle_unsupported(index: int, kind: str, codec: str, reason: str) -> None:
        info = _describe_stream(index, kind, codec)
        if policy == "drop":
            info["reason"] = reason
            result.dropped_streams.append(info)
            result.notes.append(f"显式丢弃流 #{index}（{kind}/{codec}）：{reason}")
        else:
            raise OutputError(
                "stream_copy_incompatible",
                f"流 #{index}（{kind}/{codec}）无法复制到容器 {container.extension}：{reason}；"
                "可改用其他容器或在配置中设置 streams.unsupported_stream_policy=drop 显式丢弃",
                details={"stream": info, "container": container.extension, "reason": reason},
            )

    # 其他视频流（stream copy）
    out_video_idx = 1
    for vstream in input_info.video_streams:
        if vstream.index == primary.index or vstream.attached_pic:
            continue
        maps += ["-map", f"0:{vstream.index}"]
        codec_args += [f"-c:v:{out_video_idx}", "copy"]
        result.copied_video_indices.append(vstream.index)
        result.kept_video_indices.append(vstream.index)
        out_video_idx += 1
    # 封面流（attached_pic）
    for ostream in input_info.other_streams:
        if not ostream.attached_pic:
            continue
        if not (container.extension == "mkv" or container.supports_attachments):
            # 封面在 mp4/mov 中不保证可复制
            handle_unsupported(ostream.index, "attached_pic", ostream.codec_name, "目标容器不支持复制封面流")
            continue
        maps += ["-map", f"0:{ostream.index}"]
        codec_args += [f"-c:v:{out_video_idx}", "copy"]
        disposition_args += [f"-disposition:v:{out_video_idx}", "attached_pic"]
        result.attached_pic_indices.append(ostream.index)
        result.kept_video_indices.append(ostream.index)
        out_video_idx += 1

    # 音频：始终 stream copy
    for idx, astream in enumerate(input_info.audio_streams):
        maps += ["-map", f"0:{astream.index}"]
        codec_args += [f"-c:a:{idx}", "copy"]
        result.copied_audio_indices.append(astream.index)
    # 字幕
    for sstream in input_info.subtitle_streams:
        allowed = container.copyable_subtitles
        if allowed is not None and sstream.codec_name not in allowed:
            handle_unsupported(
                sstream.index,
                "subtitle",
                sstream.codec_name,
                f"容器 {container.extension} 仅支持复制字幕类型 {', '.join(sorted(allowed))}",
            )
            continue
        out_s = len(result.copied_subtitle_indices)
        maps += ["-map", f"0:{sstream.index}"]
        codec_args += [f"-c:s:{out_s}", "copy"]
        result.copied_subtitle_indices.append(sstream.index)
    # 附件（字体等）与数据流
    for dstream in input_info.other_streams:
        if dstream.attached_pic:
            continue
        if dstream.codec_type == "attachment":
            if not container.supports_attachments:
                handle_unsupported(dstream.index, "attachment", dstream.codec_name, "目标容器不支持附件流")
                continue
            out_t = len(result.copied_attachment_indices)
            maps += ["-map", f"0:{dstream.index}"]
            codec_args += [f"-c:t:{out_t}", "copy"]
            result.copied_attachment_indices.append(dstream.index)
        elif dstream.codec_type == "data":
            if not container.supports_data:
                handle_unsupported(dstream.index, "data", dstream.codec_name, "目标容器不支持数据流复制")
                continue
            out_d = len(result.copied_data_indices)
            maps += ["-map", f"0:{dstream.index}"]
            codec_args += [f"-c:d:{out_d}", "copy"]
            result.copied_data_indices.append(dstream.index)
        else:
            handle_unsupported(
                dstream.index, dstream.codec_type, dstream.codec_name, "未知/不支持的流类型"
            )

    # 音频/字幕/附件/数据的全局 copy 兜底（无对应流时也不影响）
    if result.copied_audio_indices:
        codec_args += ["-c:a", "copy"]
    if result.copied_subtitle_indices:
        codec_args += ["-c:s", "copy"]
    if result.copied_attachment_indices:
        codec_args += ["-c:t", "copy"]
    if result.copied_data_indices:
        codec_args += ["-c:d", "copy"]

    # 章节与元数据
    has_chapters = bool(input_info.chapters)
    if has_chapters and config.streams.copy_chapters:
        result.chapters_args = ["-map_chapters", "0"]
        result.copied_chapters = True
    else:
        result.chapters_args = ["-map_chapters", "-1"]
        if has_chapters and not config.streams.copy_chapters:
            result.notes.append("按配置 copy_chapters=false 未复制章节")
    if config.streams.copy_metadata:
        result.metadata_args = ["-map_metadata", "0"]
    else:
        result.metadata_args = ["-map_metadata", "-1"]

    result.map_args = maps
    result.codec_args = codec_args
    result.disposition_args = disposition_args
    result.expected_counts = {
        "video": 1 + len(result.copied_video_indices) + len(result.attached_pic_indices),
        "audio": len(result.copied_audio_indices),
        "subtitle": len(result.copied_subtitle_indices),
        "attachment": len(result.copied_attachment_indices),
        "data": len(result.copied_data_indices),
        "chapters": len(input_info.chapters) if result.copied_chapters else 0,
    }
    return result


def build_sample_encode_command(
    ffmpeg: FFmpegService,
    adapter: Any,
    *,
    input_path: Path,
    video_stream_index: int,
    start: float,
    duration: float,
    pix_fmt: str,
    quality_value: float,
    output_path: Path,
    container_format: str = "matroska",
) -> list[str]:
    """构建单个抽样区间的编码命令（仅视频流，无音频/字幕）。"""
    encode_cfg = EncodeConfig(
        encoder=adapter.name,
        pix_fmt=pix_fmt,
        output_extension=output_path.suffix.lstrip(".") or "mkv",
        container_format=container_format,
        video_only=True,
    )
    video_args = adapter.build_video_args(encode_cfg, quality_value)
    assert ffmpeg.executable is not None
    return [
        ffmpeg.executable,
        *ffmpeg.build_base_args(),
        "-y",
        "-progress",
        "pipe:1",
        "-ss",
        f"{start:.3f}",
        "-i",
        str(input_path),
        "-t",
        f"{duration:.3f}",
        "-map",
        f"0:{video_stream_index}",
        "-an",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        *video_args,
        "-f",
        container_format,
        str(output_path),
    ]


def build_reference_extract_command(
    ffmpeg: FFmpegService,
    *,
    input_path: Path,
    video_stream_index: int,
    start: float,
    duration: float,
    output_path: Path,
) -> list[str]:
    """构建参考样本提取命令（FFV1 无损，保留像素格式与位深）。"""
    assert ffmpeg.executable is not None
    return [
        ffmpeg.executable,
        *ffmpeg.build_base_args(),
        "-y",
        "-ss",
        f"{start:.3f}",
        "-i",
        str(input_path),
        "-t",
        f"{duration:.3f}",
        "-map",
        f"0:{video_stream_index}",
        "-an",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c:v",
        "ffv1",
        "-level",
        "3",
        str(output_path),
    ]


def build_full_encode_command(
    ffmpeg: FFmpegService,
    adapter: Any,
    *,
    input_path: Path,
    output_path: Path,
    policy: StreamPolicyResult,
    pix_fmt: str,
    quality_value: float,
    container: ContainerSpec,
    timeout_progress: bool = True,
) -> list[str]:
    """构建完整正式编码命令：主视频重编码 + 其余流按策略复制。"""
    encode_cfg = EncodeConfig(
        encoder=adapter.name,
        pix_fmt=pix_fmt,
        output_extension=container.extension,
        container_format=container.muxer,
        video_only=False,
    )
    video_args = adapter.build_video_args(encode_cfg, quality_value)
    assert ffmpeg.executable is not None
    args = [
        ffmpeg.executable,
        *ffmpeg.build_base_args(),
        "-y",
    ]
    if timeout_progress:
        args += ["-progress", "pipe:1"]
    # 与参考/样本提取保持一致：全流程统一自动旋转（见 build_sample_encode_command /
    # build_reference_extract_command 均未禁用 autorotate）。
    args += ["-i", str(input_path)]
    args += policy.map_args
    args += video_args
    args += policy.codec_args
    args += policy.disposition_args
    args += policy.metadata_args
    args += policy.chapters_args
    args += ["-f", container.muxer, str(output_path)]
    return args


# ---------------------------------------------------------------------------
# 输出完整性验证
# ---------------------------------------------------------------------------
FATAL_DECODE_ERROR_PATTERNS = (
    "error while decoding",
    "file ended prematurely",
    "invalid data found",
    "could not find codec",
    "moov atom not found",
    "no frame!",
    "decode_slice_header error",
    "corrupt",
)


def decode_stderr_has_fatal(text: str) -> bool:
    """判断 stderr 是否包含明确的解码致命错误（部分容器损坏时 FFmpeg 仍返回 0）。"""
    lowered = text.lower()
    return any(pattern in lowered for pattern in FATAL_DECODE_ERROR_PATTERNS)


class DecodeCheckResult(BaseModel):
    position: float
    timestamp_seconds: float
    ok: bool
    returncode: int | None = None
    stderr_tail: str = ""
    warnings: list[str] = Field(default_factory=list)
    command: list[str] = Field(default_factory=list)


class OutputChecks(BaseModel):
    codec_match: bool = False
    dimensions_match: bool = False
    display_width_match: bool = False
    bit_depth_match: bool = False
    fps_match: bool = False
    duration_ok: bool = False
    stream_counts_ok: bool = False
    chapters_ok: bool = False
    color_metadata_ok: bool = False
    failures: list[dict[str, Any]] = Field(default_factory=list)
    input_color: dict[str, Any] = Field(default_factory=dict)
    output_color: dict[str, Any] = Field(default_factory=dict)
    input_stream_counts: dict[str, int] = Field(default_factory=dict)
    output_stream_counts: dict[str, int] = Field(default_factory=dict)
    duration_diff_seconds: float | None = None
    expected_video_codec: str = ""
    output_video_codec: str = ""
    output_pix_fmt: str = ""
    output_bit_depth: int | None = None


def validate_output_info(
    input_info: MediaInfo,
    output_info: MediaInfo,
    *,
    expected_codec: str,
    policy: StreamPolicyResult,
    container: ContainerSpec,
    duration_tolerance_seconds: float | None = None,
) -> OutputChecks:
    checks = OutputChecks(expected_video_codec=expected_codec)
    in_v = input_info.primary_video
    out_v = output_info.primary_video
    if in_v is None or out_v is None:
        checks.failures.append(
            {"code": "output_validation_failed", "message": "输出文件缺少主视频流"}
        )
        return checks
    checks.output_video_codec = out_v.codec_name
    checks.output_pix_fmt = out_v.pix_fmt
    checks.output_bit_depth = out_v.bit_depth
    checks.codec_match = out_v.codec_name == expected_codec
    if not checks.codec_match:
        checks.failures.append(
            {
                "code": "output_codec_mismatch",
                "message": f"输出视频编码 {out_v.codec_name} 与请求的 {expected_codec} 不一致",
            }
        )
    in_effective = in_v.effective_resolution()
    out_effective = out_v.effective_resolution()
    checks.dimensions_match = out_effective == in_effective
    if not checks.dimensions_match:
        checks.failures.append(
            {
                "code": "output_dimension_mismatch",
                "message": (
                    f"输出有效分辨率 {out_effective[0]}x{out_effective[1]} 与输入 "
                    f"{in_effective[0]}x{in_effective[1]} 不一致"
                    + (
                        f"（输入编码尺寸 {in_v.width}x{in_v.height}，旋转 {in_v.rotation:g}°）"
                        if in_v.rotation
                        else ""
                    )
                ),
            }
        )
    checks.display_width_match = out_v.effective_display_width() == in_v.effective_display_width()
    if not checks.display_width_match:
        checks.failures.append(
            {
                "code": "output_dimension_mismatch",
                "message": (
                    f"输出有效显示宽度 {out_v.effective_display_width()} 与输入 "
                    f"{in_v.effective_display_width()} 不一致"
                ),
            }
        )
    checks.bit_depth_match = out_v.bit_depth == in_v.bit_depth
    if not checks.bit_depth_match:
        checks.failures.append(
            {
                "code": "output_validation_failed",
                "message": f"输出位深 {out_v.bit_depth} 与输入位深 {in_v.bit_depth} 不一致",
            }
        )
    if in_v.fps > 0 and out_v.fps > 0:
        checks.fps_match = abs(out_v.fps - in_v.fps) / max(in_v.fps, out_v.fps) <= 0.01
    else:
        checks.fps_match = out_v.fps == in_v.fps
    if not checks.fps_match:
        checks.failures.append(
            {
                "code": "output_validation_failed",
                "message": f"输出帧率 {out_v.fps:.3f} 与输入帧率 {in_v.fps:.3f} 不一致",
            }
        )
    tolerance = duration_tolerance_seconds
    if tolerance is None:
        tolerance = max(0.5, 2.0 / max(in_v.fps, 1.0)) + input_info.duration * 0.002
    diff = abs(output_info.duration - input_info.duration)
    checks.duration_diff_seconds = round(diff, 4)
    checks.duration_ok = diff <= tolerance
    if not checks.duration_ok:
        checks.failures.append(
            {
                "code": "output_duration_mismatch",
                "message": f"输出时长 {output_info.duration:.3f}s 与输入时长 {input_info.duration:.3f}s 偏差 {diff:.3f}s 超出容差 {tolerance:.3f}s",
            }
        )
    in_counts = input_info.stream_counts()
    out_counts = output_info.stream_counts()
    checks.input_stream_counts = in_counts
    checks.output_stream_counts = out_counts
    expected_audio = policy.expected_counts.get("audio", 0)
    expected_subs = policy.expected_counts.get("subtitle", 0)
    expected_attach = policy.expected_counts.get("attachment", 0)
    expected_data = policy.expected_counts.get("data", 0)
    expected_video_total = policy.expected_counts.get("video", 1)
    count_problems: list[str] = []
    if out_counts.get("audio", 0) != expected_audio:
        count_problems.append(f"audio 期望 {expected_audio} 实际 {out_counts.get('audio', 0)}")
    if out_counts.get("subtitle", 0) != expected_subs:
        count_problems.append(f"subtitle 期望 {expected_subs} 实际 {out_counts.get('subtitle', 0)}")
    if out_counts.get("attachment", 0) != expected_attach:
        count_problems.append(
            f"attachment 期望 {expected_attach} 实际 {out_counts.get('attachment', 0)}"
        )
    if out_counts.get("data", 0) != expected_data:
        count_problems.append(f"data 期望 {expected_data} 实际 {out_counts.get('data', 0)}")
    # video 计数包含 attached_pic（部分容器会保留为 attached_pic）
    actual_video_primary = out_counts.get("video", 0)
    actual_video_total = actual_video_primary + out_counts.get("attached_pic", 0)
    if actual_video_total != expected_video_total:
        count_problems.append(f"video 期望 {expected_video_total} 实际 {actual_video_total}")
    checks.stream_counts_ok = not count_problems
    if count_problems:
        checks.failures.append(
            {"code": "output_stream_missing", "message": "输出流数量不符合策略：" + "；".join(count_problems)}
        )
    expected_chapters = policy.expected_counts.get("chapters", 0)
    checks.chapters_ok = len(output_info.chapters) == expected_chapters
    if not checks.chapters_ok:
        checks.failures.append(
            {
                "code": "output_validation_failed",
                "message": f"输出章节数 {len(output_info.chapters)} 与策略期望 {expected_chapters} 不一致",
            }
        )
    checks.input_color = in_v.color_summary()
    checks.output_color = out_v.color_summary()
    color_problems: list[str] = []
    for attr in ("color_range", "color_space", "color_transfer", "color_primaries"):
        src_val = getattr(in_v, attr)
        dst_val = getattr(out_v, attr)
        if src_val and src_val != "unknown":
            if (dst_val or "").lower() != src_val.lower():
                color_problems.append(f"{attr}: 输入 {src_val}，输出 {dst_val}")
    checks.color_metadata_ok = not color_problems
    if color_problems:
        checks.failures.append(
            {
                "code": "color_metadata_changed",
                "message": "输出色彩元数据与输入不一致：" + "；".join(color_problems),
            }
        )
    return checks


def run_decode_checks(
    runner: ProcessRunner,
    ffmpeg: FFmpegService,
    output_path: Path,
    duration: float,
    positions: list[float],
    *,
    timeout: float | None = None,
    cancel_event: threading.Event | None = None,
) -> list[DecodeCheckResult]:
    """对输出文件的指定相对位置执行基本解码检查（开头/中间/结尾）。"""
    executable = ffmpeg.executable
    if not executable:
        raise AvencError("ffmpeg_missing", "未找到 ffmpeg，无法执行输出解码检查")
    results: list[DecodeCheckResult] = []
    for position in positions:
        timestamp = max(0.0, min(1.0, position)) * max(0.0, duration - 0.05)
        command = [
            executable,
            *ffmpeg.build_base_args(),
            "-v",
            "error",
            "-ss",
            f"{timestamp:.3f}",
            "-i",
            str(output_path),
            "-t",
            "1.0",
            "-map",
            "0:v:0",
            "-f",
            "null",
            "-",
        ]
        result = runner.run(command, timeout=timeout or 120, cancel_event=cancel_event)
        if result.cancelled:
            raise AvencError("cancelled", f"输出解码检查被取消（位置 {position}）")
        fatal_stderr = decode_stderr_has_fatal(result.stderr_tail)
        ok = result.ok and not fatal_stderr
        warnings: list[str] = []
        if result.ok and result.stderr_tail.strip() and not fatal_stderr:
            # 退出码为 0 且未命中致命错误模式：stderr 仅作为 warning 记录，不判失败
            warnings.append("stderr 含非致命输出（已保留，不视为解码失败）")
        results.append(
            DecodeCheckResult(
                position=position,
                timestamp_seconds=round(timestamp, 3),
                ok=ok,
                returncode=result.returncode,
                stderr_tail=result.stderr_tail[-1000:],
                warnings=warnings,
                command=command,
            )
        )
    return results


def commit_output(temp_path: Path, final_path: Path, *, overwrite: bool, task_id: str) -> dict[str, Any]:
    """在临时输出验证通过后原子提交为正式文件。

    - 目标已存在且 overwrite=False：失败并保留现有文件。
    - overwrite=True：先把旧文件重命名为可恢复备份，再原子替换，成功后删除备份；
      替换失败则恢复备份。
    """
    if not temp_path.exists():
        raise OutputError("output_missing", f"临时输出文件不存在：{temp_path}")
    if final_path.exists() and not overwrite:
        raise OutputError(
            "output_exists",
            f"目标输出已存在且未指定 --overwrite：{final_path}",
            details={"output": str(final_path)},
        )
    backup: Path | None = None
    if final_path.exists():
        backup = backup_output_path(final_path, task_id)
        try:
            os.replace(final_path, backup)
        except OSError as exc:
            raise OutputError(
                "output_validation_failed",
                f"无法为覆盖操作备份旧输出文件 {final_path}：{exc}",
            ) from exc
    try:
        os.replace(temp_path, final_path)
    except OSError as exc:
        if backup is not None and backup.exists():
            try:
                os.replace(backup, final_path)
            except OSError:
                pass
        raise OutputError(
            "output_validation_failed",
            f"原子替换输出文件失败：{exc}",
            details={"temp": str(temp_path), "final": str(final_path)},
        ) from exc
    if backup is not None:
        try:
            backup.unlink()
        except OSError:
            pass
    return {
        "committed": True,
        "final_path": str(final_path),
        "replaced_existing": backup is not None,
    }


def restore_backup_output(backup_path: Path, final_path: Path) -> bool:
    """将覆盖备份恢复为正式输出（用于提交中断后的恢复）。返回是否执行了恢复。"""
    if not backup_path.exists():
        return False
    final_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(backup_path, final_path)
    return True


def isolate_temp_file(temp_path: Path, task_id: str, keep: bool) -> str | None:
    """隔离失败任务的临时文件：keep=True 时重命名为隔离文件并返回路径，否则删除。"""
    if not temp_path.exists():
        return None
    if keep:
        isolated = temp_path.with_name(f"{temp_path.stem}.failed.{uuid.uuid4().hex[:8]}{temp_path.suffix}")
        try:
            os.replace(temp_path, isolated)
            return str(isolated)
        except OSError:
            return str(temp_path)
    try:
        temp_path.unlink()
    except OSError:
        pass
    return None


def write_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, default=str)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def wall_time() -> float:
    return time.monotonic()
