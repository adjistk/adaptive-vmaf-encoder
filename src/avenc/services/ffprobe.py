"""FFprobe 服务：调用 ffprobe 并将 JSON 解析为 MediaInfo。"""

from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from avenc.errors import AvencError, InputError
from avenc.models.media_info import (
    HDR_TRANSFERS,
    AudioStream,
    ChapterInfo,
    MediaInfo,
    OtherStream,
    SubtitleStream,
    VideoStream,
    detect_bit_depth,
    parse_fraction,
)
from avenc.services.process_runner import ProcessResult, ProcessRunner

ENV_FFPROBE = "AVENC_FFPROBE"


def resolve_ffprobe() -> str | None:
    override = os.environ.get(ENV_FFPROBE)
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    return shutil.which("ffprobe")


def _to_int(value: Any, default: int | None = None) -> int | None:
    if value is None or value == "N/A":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float | None = None) -> float | None:
    if value is None or value == "N/A":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _tags(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def _detect_dolby_vision(stream_raw: dict[str, Any]) -> bool:
    for item in stream_raw.get("side_data_list", []) or []:
        if not isinstance(item, dict):
            continue
        side_type = str(item.get("side_data_type", "")).lower()
        if "dovi" in side_type or "dolby vision" in side_type:
            return True
    tags = _tags(stream_raw.get("tags"))
    for key, value in tags.items():
        if "dovi" in key.lower() or "dolby vision" in value.lower():
            return True
    codec_tag = str(stream_raw.get("codec_tag_string", "")).lower()
    return codec_tag in {"dvh1", "dvhe", "dva1", "dvav"}


def _normalize_rotation(value: float) -> float:
    normalized = value % 360.0
    if normalized >= 180.0:
        normalized -= 360.0
    normalized = round(normalized, 3)
    return 0.0 if normalized == 0 else normalized


def _detect_rotation(stream_raw: dict[str, Any]) -> float:
    """解析 Display Matrix / 旧式 rotate tag 的旋转角度（度）。"""
    for item in stream_raw.get("side_data_list", []) or []:
        if not isinstance(item, dict):
            continue
        rotation = item.get("rotation")
        if rotation is not None:
            try:
                return _normalize_rotation(float(rotation))
            except (TypeError, ValueError):
                continue
    tags = _tags(stream_raw.get("tags"))
    if "rotate" in tags:
        try:
            return _normalize_rotation(float(tags["rotate"]))
        except (TypeError, ValueError):
            pass
    return 0.0


def _parse_video_stream(raw: dict[str, Any]) -> VideoStream:
    disposition = raw.get("disposition") or {}
    attached_pic = bool(disposition.get("attached_pic", 0))
    r_rate = str(raw.get("r_frame_rate", "0/1"))
    avg_rate = str(raw.get("avg_frame_rate", "0/1"))
    r_fps = parse_fraction(r_rate)
    avg_fps = parse_fraction(avg_rate)
    fps = avg_fps if avg_fps > 0 else r_fps
    variable = False
    if r_fps > 0 and avg_fps > 0:
        variable = abs(r_fps - avg_fps) / max(r_fps, avg_fps) > 0.01
    pix_fmt = str(raw.get("pix_fmt") or "unknown")
    bit_depth = detect_bit_depth(pix_fmt, raw.get("bits_per_raw_sample"))
    transfer = raw.get("color_transfer")
    transfer_str = str(transfer) if transfer not in (None, "unknown", "") else None
    nb_frames = _to_int(raw.get("nb_frames"))
    return VideoStream(
        index=int(raw.get("index", 0)),
        codec_name=str(raw.get("codec_name") or "unknown"),
        codec_long_name=raw.get("codec_long_name"),
        profile=raw.get("profile"),
        width=int(raw.get("width") or 0),
        height=int(raw.get("height") or 0),
        coded_width=_to_int(raw.get("coded_width")),
        coded_height=_to_int(raw.get("coded_height")),
        pix_fmt=pix_fmt,
        bit_depth=bit_depth,
        r_frame_rate=r_rate,
        avg_frame_rate=avg_rate,
        fps=fps,
        duration=_to_float(raw.get("duration")),
        nb_frames=nb_frames,
        time_base=raw.get("time_base"),
        start_time=_to_float(raw.get("start_time")),
        color_range=raw.get("color_range"),
        color_space=raw.get("color_space"),
        color_transfer=transfer_str,
        color_primaries=raw.get("color_primaries"),
        sample_aspect_ratio=raw.get("sample_aspect_ratio"),
        display_aspect_ratio=raw.get("display_aspect_ratio"),
        bit_rate=_to_int(raw.get("bit_rate")),
        attached_pic=attached_pic,
        variable_frame_rate=variable,
        is_hdr=bool(transfer_str and transfer_str.lower() in HDR_TRANSFERS),
        dolby_vision=_detect_dolby_vision(raw),
        rotation=_detect_rotation(raw),
        tags=_tags(raw.get("tags")),
    )


def _parse_audio_stream(raw: dict[str, Any]) -> AudioStream:
    tags = _tags(raw.get("tags"))
    return AudioStream(
        index=int(raw.get("index", 0)),
        codec_name=str(raw.get("codec_name") or "unknown"),
        profile=raw.get("profile"),
        channels=_to_int(raw.get("channels")),
        channel_layout=raw.get("channel_layout"),
        sample_rate=_to_int(raw.get("sample_rate")),
        bit_rate=_to_int(raw.get("bit_rate")),
        duration=_to_float(raw.get("duration")),
        language=tags.get("language"),
        title=tags.get("title"),
        tags=tags,
    )


def _parse_subtitle_stream(raw: dict[str, Any]) -> SubtitleStream:
    tags = _tags(raw.get("tags"))
    return SubtitleStream(
        index=int(raw.get("index", 0)),
        codec_name=str(raw.get("codec_name") or "unknown"),
        language=tags.get("language"),
        title=tags.get("title"),
        width=_to_int(raw.get("width")),
        height=_to_int(raw.get("height")),
        tags=tags,
    )


def parse_ffprobe_json(data: dict[str, Any], path: Path) -> MediaInfo:
    """将 ffprobe JSON 输出解析为 MediaInfo。"""
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video_streams: list[VideoStream] = []
    audio_streams: list[AudioStream] = []
    subtitle_streams: list[SubtitleStream] = []
    other_streams: list[OtherStream] = []

    for raw in streams:
        if not isinstance(raw, dict):
            continue
        codec_type = str(raw.get("codec_type") or "unknown")
        disposition = raw.get("disposition") or {}
        attached_pic = bool(disposition.get("attached_pic", 0))
        if codec_type == "video":
            if attached_pic:
                other_streams.append(
                    OtherStream(
                        index=int(raw.get("index", 0)),
                        codec_type="video",
                        codec_name=str(raw.get("codec_name") or "unknown"),
                        attached_pic=True,
                        tags=_tags(raw.get("tags")),
                    )
                )
            else:
                video_streams.append(_parse_video_stream(raw))
        elif codec_type == "audio":
            audio_streams.append(_parse_audio_stream(raw))
        elif codec_type == "subtitle":
            subtitle_streams.append(_parse_subtitle_stream(raw))
        else:
            tags = _tags(raw.get("tags"))
            other_streams.append(
                OtherStream(
                    index=int(raw.get("index", 0)),
                    codec_type=codec_type,
                    codec_name=str(raw.get("codec_name") or "unknown"),
                    attached_pic=attached_pic,
                    filename=tags.get("filename"),
                    mimetype=tags.get("mimetype"),
                    tags=tags,
                )
            )

    chapters_raw = data.get("chapters") or []
    chapters: list[ChapterInfo] = []
    for idx, raw in enumerate(chapters_raw):
        if not isinstance(raw, dict):
            continue
        chapters.append(
            ChapterInfo(
                index=idx,
                start_time=_to_float(raw.get("start_time"), 0.0) or 0.0,
                end_time=_to_float(raw.get("end_time"), 0.0) or 0.0,
                title=_tags(raw.get("tags")).get("title"),
            )
        )

    format_name = str(fmt.get("format_name") or "")
    container_name = format_name.split(",")[0] if format_name else ""
    duration = _to_float(fmt.get("duration"), 0.0) or 0.0
    if duration <= 0.0 and video_streams:
        first = video_streams[0]
        duration = first.duration or 0.0

    return MediaInfo(
        path=str(path),
        format_name=format_name,
        format_long_name=fmt.get("format_long_name"),
        duration=duration,
        size=_to_int(fmt.get("size"), 0) or 0,
        bit_rate=_to_int(fmt.get("bit_rate")),
        start_time=_to_float(fmt.get("start_time"), 0.0) or 0.0,
        container_name=container_name,
        tags=_tags(fmt.get("tags")),
        video_streams=video_streams,
        audio_streams=audio_streams,
        subtitle_streams=subtitle_streams,
        other_streams=other_streams,
        chapters=chapters,
    )


class FFprobeService:
    """FFprobe 封装。"""

    def __init__(self, runner: ProcessRunner, executable: str | None = None, *, timeout: float = 120.0) -> None:
        self.runner = runner
        self.executable = executable or resolve_ffprobe()
        self.timeout = timeout
        self.cancel_event: threading.Event | None = None

    @property
    def available(self) -> bool:
        return bool(self.executable)

    def version(self) -> str:
        if not self.executable:
            raise AvencError("ffprobe_missing", "未找到 ffprobe 可执行文件")
        result = self.runner.run([self.executable, "-version"], timeout=30)
        if not result.ok:
            raise AvencError("ffprobe_missing", "ffprobe 无法执行", details={"stderr": result.stderr_tail})
        first_line = result.stdout.splitlines()[0] if result.stdout else ""
        parts = first_line.split()
        return parts[2] if len(parts) >= 3 else first_line

    def probe_raw(
        self, path: Path, *, timeout: float | None = None, count_packets: bool = False
    ) -> dict[str, Any]:
        if not self.executable:
            raise AvencError(
                "ffprobe_missing",
                "未找到 ffprobe；请安装 FFmpeg 或设置环境变量 AVENC_FFPROBE",
            )
        if not path.exists():
            raise InputError("input_missing", f"输入文件不存在：{path}", details={"path": str(path)})
        if not path.is_file():
            raise InputError("input_invalid", f"输入路径不是文件：{path}", details={"path": str(path)})
        command = [
            self.executable,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            "-show_chapters",
        ]
        if count_packets:
            command.append("-count_packets")
        command.append(str(path))
        result: ProcessResult = self.runner.run(
            command, timeout=timeout or self.timeout, cancel_event=self.cancel_event
        )
        if result.cancelled:
            raise AvencError("cancelled", f"ffprobe 探测被取消：{path}")
        if result.timed_out:
            raise AvencError("process_timeout", f"ffprobe 探测超时：{path}")
        if not result.ok:
            raise AvencError(
                "ffprobe_failed",
                f"ffprobe 无法解析文件（退出码 {result.returncode}）：{path}",
                details={
                    "path": str(path),
                    "returncode": result.returncode,
                    "failure_category": result.failure_category,
                    "stderr": result.stderr_tail[-4000:],
                },
            )
        try:
            payload = json.loads(result.stdout)
        except ValueError as exc:
            raise AvencError(
                "ffprobe_failed", f"ffprobe 输出不是合法 JSON：{exc}", details={"path": str(path)}
            ) from exc
        if not isinstance(payload, dict):
            raise AvencError("ffprobe_failed", "ffprobe 输出格式异常", details={"path": str(path)})
        return payload

    def probe(self, path: Path, *, timeout: float | None = None) -> MediaInfo:
        raw = self.probe_raw(path, timeout=timeout)
        return parse_ffprobe_json(raw, path)

    def probe_with_packet_count(self, path: Path, *, timeout: float | None = None) -> tuple[MediaInfo, int | None]:
        """一次 ffprobe 调用同时返回元数据与主视频流实际 packet 数（不可用时为 None）。"""
        raw = self.probe_raw(path, timeout=timeout, count_packets=True)
        info = parse_ffprobe_json(raw, path)
        video = info.primary_video
        packets: int | None = None
        if video is not None:
            for raw_stream in raw.get("streams") or []:
                if isinstance(raw_stream, dict) and raw_stream.get("index") == video.index:
                    packets = _to_int(raw_stream.get("nb_read_packets"))
                    break
        return info, packets

    def count_video_packets(
        self, path: Path, *, timeout: float | None = None, strict: bool = False
    ) -> int | None:
        """统计视频流实际 packet 数（仅解封装，不解码）。

        strict=False 时执行失败返回 None，供调用方回退估算；
        strict=True 时超时/执行失败抛出明确错误，无法解析计数时返回 None。
        """
        return self._count_video_items(
            path, "-count_packets", "nb_read_packets", timeout=timeout, strict=strict
        )

    def count_video_frames(
        self, path: Path, *, timeout: float | None = None, strict: bool = False
    ) -> int | None:
        """统计视频流实际解码帧数（需要完整解码，开销较大，仅作权威兜底）。

        strict=False 时执行失败返回 None；strict=True 时超时/执行失败抛出明确错误。
        """
        return self._count_video_items(path, "-count_frames", "nb_read_frames", timeout=timeout, strict=strict)

    def _count_video_items(
        self,
        path: Path,
        count_flag: str,
        field: str,
        *,
        timeout: float | None = None,
        strict: bool = False,
    ) -> int | None:
        if not self.executable:
            if strict:
                raise AvencError(
                    "ffprobe_missing",
                    "未找到 ffprobe；请安装 FFmpeg 或设置环境变量 AVENC_FFPROBE",
                )
            return None
        if not path.exists():
            if strict:
                raise InputError("input_missing", f"输入文件不存在：{path}", details={"path": str(path)})
            return None
        command = [
            self.executable,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            count_flag,
            "-show_entries",
            f"stream={field}",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
        result: ProcessResult = self.runner.run(
            command, timeout=timeout or self.timeout, cancel_event=self.cancel_event
        )
        if result.cancelled:
            raise AvencError("cancelled", f"ffprobe 计数被取消：{path}")
        if result.timed_out:
            if strict:
                raise AvencError(
                    "process_timeout",
                    f"ffprobe 计数超时：{path}",
                    details={"path": str(path), "command": command},
                )
            return None
        if not result.ok:
            if strict:
                raise AvencError(
                    "ffprobe_failed",
                    f"ffprobe 无法统计视频帧数（退出码 {result.returncode}）：{path}",
                    details={
                        "path": str(path),
                        "returncode": result.returncode,
                        "failure_category": result.failure_category,
                        "stderr": result.stderr_tail[-4000:],
                    },
                )
            return None
        for line in result.stdout.splitlines():
            value = line.strip()
            if not value or value == "N/A":
                continue
            try:
                return int(value)
            except ValueError:
                return None
        return None

    def probe_range(
        self,
        path: Path,
        start: float,
        duration: float,
        *,
        stream_index: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """只读检查指定时间范围内的视频包统计（不写任何输出文件）。"""
        if not self.executable:
            raise AvencError(
                "ffprobe_missing",
                "未找到 ffprobe；请安装 FFmpeg 或设置环境变量 AVENC_FFPROBE",
            )
        if not path.exists():
            raise InputError("input_missing", f"输入文件不存在：{path}", details={"path": str(path)})
        if start < 0 or duration <= 0:
            raise AvencError(
                "invalid_argument",
                f"时间范围非法：start={start}, duration={duration}",
            )
        spec = f"{start:.6f}%+{duration:.6f}"
        command = [
            self.executable,
            "-v",
            "error",
            "-select_streams",
            str(stream_index) if stream_index is not None else "v:0",
            "-read_intervals",
            spec,
            "-show_entries",
            "packet=pts_time,dts_time,size,flags,stream_index",
            "-print_format",
            "json",
            str(path),
        ]
        result: ProcessResult = self.runner.run(
            command, timeout=timeout or self.timeout, cancel_event=self.cancel_event
        )
        if result.cancelled:
            raise AvencError("cancelled", f"ffprobe 区间检查被取消：{path}")
        if result.timed_out:
            raise AvencError("process_timeout", f"ffprobe 区间检查超时：{path}")
        if not result.ok:
            raise AvencError(
                "ffprobe_failed",
                f"ffprobe 区间检查失败（退出码 {result.returncode}）：{path}",
                details={
                    "path": str(path),
                    "returncode": result.returncode,
                    "failure_category": result.failure_category,
                    "stderr": result.stderr_tail[-4000:],
                },
            )
        try:
            payload = json.loads(result.stdout or "{}")
        except ValueError as exc:
            raise AvencError("ffprobe_failed", f"ffprobe 区间输出不是合法 JSON：{exc}") from exc
        packets = payload.get("packets", []) if isinstance(payload, dict) else []
        total_bytes = 0
        keyframes = 0
        pts_values: list[float] = []
        for raw in packets:
            if not isinstance(raw, dict):
                continue
            total_bytes += _to_int(raw.get("size"), 0) or 0
            flags = str(raw.get("flags", ""))
            if "K" in flags:
                keyframes += 1
            for key in ("pts_time", "dts_time"):
                value = _to_float(raw.get(key))
                if value is not None:
                    pts_values.append(value)
                    break
        return {
            "start_seconds": round(start, 6),
            "duration_seconds": round(duration, 6),
            "end_seconds": round(start + duration, 6),
            "stream_index": stream_index,
            "video_packets": len(packets),
            "video_bytes": total_bytes,
            "keyframe_count": keyframes,
            "avg_bitrate_kbps": round(total_bytes * 8.0 / duration / 1000.0, 3) if duration > 0 else 0.0,
            "first_packet_pts": round(min(pts_values), 6) if pts_values else None,
            "last_packet_pts": round(max(pts_values), 6) if pts_values else None,
        }
