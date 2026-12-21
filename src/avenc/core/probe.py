"""媒体探测封装与前置校验。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from avenc.errors import AvencError, InputError
from avenc.models.encode_config import AppConfig
from avenc.models.media_info import MediaInfo
from avenc.services.ffprobe import FFprobeService
from avenc.services.output_manager import validate_dolby_vision


def probe_media(ffprobe: FFprobeService, path: Path) -> MediaInfo:
    """探测媒体文件并要求存在可处理的主视频流。"""
    if not path.exists():
        raise InputError("input_missing", f"输入文件不存在：{path}", details={"path": str(path)})
    try:
        info = ffprobe.probe(path)
    except AvencError:
        raise
    if info.primary_video is None:
        raise InputError(
            "no_video_stream",
            f"输入文件不包含非 attached-picture 的主视频流：{path}",
            details={"path": str(path)},
        )
    if info.duration <= 0:
        raise InputError(
            "input_invalid",
            f"无法确定输入视频时长：{path}",
            details={"path": str(path), "duration": info.duration},
        )
    return info


def collect_input_warnings(info: MediaInfo) -> list[str]:
    """探测结果中的多流 / VFR / HDR / 封面 / 数据流等提示，不能默默遗漏。"""
    warnings: list[str] = []
    video = info.primary_video
    if video is None:
        return warnings
    if video.variable_frame_rate:
        warnings.append(
            f"检测到可变帧率（VFR）输入：r_frame_rate={video.r_frame_rate}, avg_frame_rate={video.avg_frame_rate}"
        )
    if video.is_hdr10:
        warnings.append("检测到 HDR10（PQ / smpte2084）输入：不会自动转为 SDR 或色调映射，色彩元数据将被比对。")
    elif video.is_hlg:
        warnings.append("检测到 HLG（arib-std-b67）输入：不会自动转为 SDR 或色调映射，色彩元数据将被比对。")
    if video.is_10bit:
        warnings.append(f"检测到 10-bit 输入（{video.pix_fmt}）：编码器输入像素格式将按显式映射表适配，不会静默降位深。")
    other_videos = [s for s in info.video_streams if s.index != video.index and not s.attached_pic]
    if other_videos:
        warnings.append(
            "检测到多个视频流：主视频流 #{} 将重编码，其他视频流 {} 按 stream copy 保留。".format(
                video.index, ", ".join(f"#{s.index}({s.codec_name})" for s in other_videos)
            )
        )
    attached = [s for s in info.other_streams if s.attached_pic]
    if attached:
        warnings.append(
            "检测到封面流（attached_pic）：" + ", ".join(f"#{s.index}({s.codec_name})" for s in attached)
        )
    attachments = [s for s in info.other_streams if s.codec_type == "attachment"]
    if attachments:
        names = ", ".join(f"#{s.index}({s.filename or s.codec_name})" for s in attachments)
        warnings.append(f"检测到附件流：{names}（MKV 可保留，MP4 可能不兼容）")
    data_streams = [s for s in info.other_streams if s.codec_type == "data"]
    if data_streams:
        warnings.append(
            "检测到数据流：" + ", ".join(f"#{s.index}({s.codec_name})" for s in data_streams)
        )
    if info.subtitle_streams:
        warnings.append(
            "检测到字幕流："
            + ", ".join(f"#{s.index}({s.codec_name})" for s in info.subtitle_streams)
            + "；默认 stream copy（MP4 仅支持 mov_text 复制，不兼容时将按策略失败或显式丢弃）。"
        )
    return warnings


def preflight_input(info: MediaInfo, config: AppConfig) -> list[str]:
    """编码前校验：Dolby Vision 策略 + 收集输入提醒。"""
    warnings = validate_dolby_vision(info, config)
    warnings.extend(collect_input_warnings(info))
    return warnings


def input_summary_dict(info: MediaInfo) -> dict[str, Any]:
    return info.model_dump(mode="json")
