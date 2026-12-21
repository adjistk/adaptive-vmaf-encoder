"""媒体信息数据模型。"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field


def parse_fraction(value: str | None) -> float:
    """解析 FFprobe 的有理数字符串（如 ``30000/1001``）。"""
    if not value:
        return 0.0
    try:
        if "/" in value:
            num_s, den_s = value.split("/", 1)
            den = int(den_s)
            if den == 0:
                return 0.0
            return float(Fraction(int(num_s), den))
        return float(value)
    except (ValueError, ZeroDivisionError):
        return 0.0


_PIX_FMT_DEPTHS: dict[str, int] = {
    "yuv420p": 8,
    "yuvj420p": 8,
    "yuv422p": 8,
    "yuvj422p": 8,
    "yuv444p": 8,
    "yuvj444p": 8,
    "nv12": 8,
    "nv21": 8,
    "gray": 8,
    "yuv420p10le": 10,
    "yuv422p10le": 10,
    "yuv444p10le": 10,
    "p010le": 10,
    "nv15le": 10,
    "yuv420p12le": 12,
    "yuv422p12le": 12,
    "yuv444p12le": 12,
    "p016le": 16,
    "yuv420p16le": 16,
    "yuv422p16le": 16,
    "yuv444p16le": 16,
}

HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


def detect_bit_depth(pix_fmt: str | None, bits_per_raw_sample: str | int | None = None) -> int:
    if bits_per_raw_sample not in (None, "", "N/A", 0, "0"):
        try:
            depth = int(bits_per_raw_sample)
            if depth > 0:
                return depth
        except (TypeError, ValueError):
            pass
    if not pix_fmt:
        return 8
    if pix_fmt in _PIX_FMT_DEPTHS:
        return _PIX_FMT_DEPTHS[pix_fmt]
    # 通用解析：p010/p016、xxx10le/12le/16le
    if pix_fmt.startswith("p01"):
        return 10
    if pix_fmt.startswith("p016"):
        return 16
    for depth in (16, 14, 12, 10, 9):
        if f"{depth}le" in pix_fmt or f"{depth}be" in pix_fmt:
            return depth
    return 8


class VideoStream(BaseModel):
    index: int
    codec_name: str = "unknown"
    codec_long_name: str | None = None
    profile: str | None = None
    width: int = 0
    height: int = 0
    coded_width: int | None = None
    coded_height: int | None = None
    pix_fmt: str = "unknown"
    bit_depth: int = 8
    r_frame_rate: str = "0/1"
    avg_frame_rate: str = "0/1"
    fps: float = 0.0
    duration: float | None = None
    nb_frames: int | None = None
    time_base: str | None = None
    start_time: float | None = None
    color_range: str | None = None
    color_space: str | None = None
    color_transfer: str | None = None
    color_primaries: str | None = None
    sample_aspect_ratio: str | None = None
    display_aspect_ratio: str | None = None
    bit_rate: int | None = None
    attached_pic: bool = False
    variable_frame_rate: bool = False
    is_hdr: bool = False
    dolby_vision: bool = False
    rotation: float = 0.0
    tags: dict[str, str] = Field(default_factory=dict)

    @property
    def is_10bit(self) -> bool:
        return self.bit_depth > 8

    @property
    def is_hdr10(self) -> bool:
        return (self.color_transfer or "").lower() == "smpte2084"

    @property
    def is_hlg(self) -> bool:
        return (self.color_transfer or "").lower() == "arib-std-b67"

    def color_summary(self) -> dict[str, Any]:
        return {
            "pix_fmt": self.pix_fmt,
            "bit_depth": self.bit_depth,
            "color_range": self.color_range,
            "color_space": self.color_space,
            "color_transfer": self.color_transfer,
            "color_primaries": self.color_primaries,
            "is_hdr": self.is_hdr,
            "dolby_vision": self.dolby_vision,
        }

    def display_width(self) -> int:
        """考虑 SAR 的显示宽度。"""
        if not self.sample_aspect_ratio or self.sample_aspect_ratio in ("0:1", "1:1", "N/A"):
            return self.width
        try:
            num_s, den_s = self.sample_aspect_ratio.split(":")
            sar = int(num_s) / int(den_s)
        except (ValueError, ZeroDivisionError):
            return self.width
        return int(round(self.width * sar))

    @property
    def quarter_turn(self) -> bool:
        """旋转元数据是否为 90°/270°（宽高对调）。"""
        return int(round(abs(self.rotation))) % 180 == 90

    def effective_resolution(self) -> tuple[int, int]:
        """应用旋转元数据后的有效显示分辨率（宽, 高）。"""
        if self.quarter_turn:
            return (self.height, self.width)
        return (self.width, self.height)

    def effective_display_width(self) -> int:
        """应用旋转元数据后的有效显示宽度。"""
        if self.quarter_turn:
            return self.height
        return self.display_width()


class AudioStream(BaseModel):
    index: int
    codec_name: str = "unknown"
    profile: str | None = None
    channels: int | None = None
    channel_layout: str | None = None
    sample_rate: int | None = None
    bit_rate: int | None = None
    duration: float | None = None
    language: str | None = None
    title: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class SubtitleStream(BaseModel):
    index: int
    codec_name: str = "unknown"
    language: str | None = None
    title: str | None = None
    width: int | None = None
    height: int | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class OtherStream(BaseModel):
    index: int
    codec_type: str
    codec_name: str = "unknown"
    attached_pic: bool = False
    filename: str | None = None
    mimetype: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class ChapterInfo(BaseModel):
    index: int
    start_time: float = 0.0
    end_time: float = 0.0
    title: str | None = None


class MediaInfo(BaseModel):
    path: str
    format_name: str = ""
    format_long_name: str | None = None
    duration: float = 0.0
    size: int = 0
    bit_rate: int | None = None
    start_time: float = 0.0
    container_name: str = ""
    tags: dict[str, str] = Field(default_factory=dict)
    video_streams: list[VideoStream] = Field(default_factory=list)
    audio_streams: list[AudioStream] = Field(default_factory=list)
    subtitle_streams: list[SubtitleStream] = Field(default_factory=list)
    other_streams: list[OtherStream] = Field(default_factory=list)
    chapters: list[ChapterInfo] = Field(default_factory=list)

    @property
    def extension(self) -> str:
        return Path(self.path).suffix.lstrip(".").lower()

    @property
    def primary_video(self) -> VideoStream | None:
        for stream in self.video_streams:
            if not stream.attached_pic:
                return stream
        return None

    @property
    def has_dolby_vision(self) -> bool:
        primary = self.primary_video
        return bool(primary and primary.dolby_vision)

    @property
    def is_hdr(self) -> bool:
        primary = self.primary_video
        return bool(primary and primary.is_hdr)

    @property
    def is_10bit(self) -> bool:
        primary = self.primary_video
        return bool(primary and primary.is_10bit)

    def stream_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {
            "video": len([s for s in self.video_streams if not s.attached_pic]),
            "audio": len(self.audio_streams),
            "subtitle": len(self.subtitle_streams),
            "attached_pic": len([s for s in self.other_streams if s.attached_pic]),
        }
        for stream in self.other_streams:
            if not stream.attached_pic:
                counts[stream.codec_type] = counts.get(stream.codec_type, 0) + 1
        return counts

    def summary(self) -> dict[str, Any]:
        video = self.primary_video
        return {
            "path": self.path,
            "container": self.format_name,
            "duration_seconds": self.duration,
            "size_bytes": self.size,
            "video_stream_count": len([s for s in self.video_streams if not s.attached_pic]),
            "audio_stream_count": len(self.audio_streams),
            "subtitle_stream_count": len(self.subtitle_streams),
            "chapter_count": len(self.chapters),
            "primary_video": video.color_summary() | {"codec": video.codec_name, "width": video.width, "height": video.height, "fps": video.fps}
            if video
            else None,
        }


class StreamPolicyResult(BaseModel):
    """流保留策略的执行结果。"""

    container: str = ""
    muxer: str = ""
    primary_video_index: int | None = None
    map_args: list[str] = Field(default_factory=list)
    codec_args: list[str] = Field(default_factory=list)
    disposition_args: list[str] = Field(default_factory=list)
    kept_video_indices: list[int] = Field(default_factory=list)
    encoded_video_index: int | None = None
    copied_video_indices: list[int] = Field(default_factory=list)
    copied_audio_indices: list[int] = Field(default_factory=list)
    copied_subtitle_indices: list[int] = Field(default_factory=list)
    copied_attachment_indices: list[int] = Field(default_factory=list)
    copied_data_indices: list[int] = Field(default_factory=list)
    attached_pic_indices: list[int] = Field(default_factory=list)
    dropped_streams: list[dict[str, Any]] = Field(default_factory=list)
    chapters_args: list[str] = Field(default_factory=list)
    metadata_args: list[str] = Field(default_factory=list)
    expected_counts: dict[str, int] = Field(default_factory=dict)
    copied_chapters: bool = False
    notes: list[str] = Field(default_factory=list)


StreamKind = Literal["video", "audio", "subtitle", "data", "attachment"]
