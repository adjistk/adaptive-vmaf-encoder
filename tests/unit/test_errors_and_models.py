from __future__ import annotations

from pathlib import Path

import pytest

from avenc.errors import (
    ERROR_REGISTRY,
    EXIT_CONFIG,
    EXIT_ENVIRONMENT,
    EXIT_INPUT,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_QUALITY_UNREACHABLE,
    EXIT_SEARCH_UNSTABLE,
    EXIT_UNSUPPORTED,
    AvencError,
    ConfigError,
)
from avenc.models.media_info import (
    MediaInfo,
    VideoStream,
    detect_bit_depth,
    parse_fraction,
)
from avenc.services.ffprobe import parse_ffprobe_json


def test_error_registry_complete() -> None:
    assert ERROR_REGISTRY
    for code, info in ERROR_REGISTRY.items():
        assert info.hint.strip(), code
        assert info.exit_code != 0, code


def test_exit_codes_are_distinct_and_documented() -> None:
    assert EXIT_OK == 0
    assert len({EXIT_CONFIG, EXIT_ENVIRONMENT, EXIT_UNSUPPORTED, EXIT_INPUT, EXIT_PARTIAL}) >= 4
    assert EXIT_QUALITY_UNREACHABLE == 6
    assert EXIT_SEARCH_UNSTABLE == 7
    assert EXIT_INTERRUPTED == 8


def test_avenc_error_to_dict_and_hint() -> None:
    exc = AvencError("encoder_unavailable", "encoder missing", details={"encoder": "av1_nvenc"})
    payload = exc.to_dict()
    assert payload["code"] == "encoder_unavailable"
    assert payload["exit_code"] == EXIT_UNSUPPORTED
    assert payload["hint"]
    assert payload["details"] == {"encoder": "av1_nvenc"}


def test_custom_hint_overrides_registry() -> None:
    exc = AvencError("encoder_unavailable", "x", hint="custom")
    assert exc.hint == "custom"
    assert ConfigError("bad config").exit_code == EXIT_CONFIG


def test_parse_fraction() -> None:
    assert parse_fraction("30000/1001") == pytest.approx(29.970, abs=1e-3)
    assert parse_fraction("25/1") == 25.0
    assert parse_fraction("24") == 24.0
    assert parse_fraction("0/0") == 0.0
    assert parse_fraction("bad") == 0.0
    assert parse_fraction(None) == 0.0


def test_detect_bit_depth() -> None:
    assert detect_bit_depth("yuv420p") == 8
    assert detect_bit_depth("yuv420p10le") == 10
    assert detect_bit_depth("p010le") == 10
    assert detect_bit_depth("yuv444p12le") == 12
    assert detect_bit_depth("p016le") == 16
    assert detect_bit_depth("someformat", "10") == 10


SAMPLE_PROBE: dict[str, object] = {
    "format": {
        "format_name": "matroska,webm",
        "format_long_name": "Matroska / WebM",
        "duration": "120.500000",
        "size": "1048576",
        "bit_rate": "69612",
        "start_time": "0.000000",
        "tags": {"title": "Test Movie"},
    },
    "streams": [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "hevc",
            "width": 1920,
            "height": 1080,
            "pix_fmt": "yuv420p10le",
            "r_frame_rate": "24000/1001",
            "avg_frame_rate": "24000/1001",
            "duration": "120.5",
            "nb_frames": "2890",
            "color_transfer": "smpte2084",
            "color_primaries": "bt2020",
            "color_space": "bt2020nc",
            "color_range": "tv",
            "disposition": {"attached_pic": 0},
            "side_data_list": [{"side_data_type": "DOVI configuration record"}],
            "tags": {"language": "eng"},
        },
        {
            "index": 1,
            "codec_type": "audio",
            "codec_name": "aac",
            "channels": 2,
            "channel_layout": "stereo",
            "sample_rate": "48000",
            "disposition": {"attached_pic": 0},
            "tags": {"language": "jpn", "title": "Main"},
        },
        {
            "index": 2,
            "codec_type": "subtitle",
            "codec_name": "subrip",
            "disposition": {"attached_pic": 0},
            "tags": {"language": "eng"},
        },
        {
            "index": 3,
            "codec_type": "video",
            "codec_name": "mjpeg",
            "width": 600,
            "height": 600,
            "pix_fmt": "yuvj420p",
            "disposition": {"attached_pic": 1},
        },
        {
            "index": 4,
            "codec_type": "audio",
            "codec_name": "ac3",
            "channels": 6,
            "sample_rate": "48000",
            "disposition": {"attached_pic": 0},
        },
        {
            "index": 5,
            "codec_type": "attachment",
            "codec_name": "ttf",
            "disposition": {"attached_pic": 0},
            "tags": {"filename": "font.ttf", "mimetype": "application/x-truetype-font"},
        },
    ],
    "chapters": [
        {"start_time": "0.000000", "end_time": "60.000000", "tags": {"title": "Chapter 1"}},
    ],
}


def test_parse_ffprobe_json_full_media() -> None:
    info = parse_ffprobe_json(SAMPLE_PROBE, Path("C:/media/movie.mkv"))
    assert info.container_name == "matroska"
    assert info.duration == pytest.approx(120.5)
    assert info.size == 1048576
    assert info.extension == "mkv"
    primary = info.primary_video
    assert primary is not None
    assert primary.codec_name == "hevc"
    assert primary.bit_depth == 10
    assert primary.is_hdr
    assert primary.is_hdr10
    assert primary.dolby_vision
    assert info.has_dolby_vision
    assert info.is_10bit
    assert primary.fps == pytest.approx(23.976, abs=1e-2)
    assert not primary.variable_frame_rate
    assert len(info.audio_streams) == 2
    assert info.audio_streams[0].language == "jpn"
    assert len(info.subtitle_streams) == 1
    assert len(info.other_streams) == 2
    attached = [s for s in info.other_streams if s.attached_pic]
    assert len(attached) == 1 and attached[0].codec_name == "mjpeg"
    attachments = [s for s in info.other_streams if s.codec_type == "attachment"]
    assert attachments[0].filename == "font.ttf"
    assert len(info.chapters) == 1 and info.chapters[0].title == "Chapter 1"
    counts = info.stream_counts()
    assert counts["video"] == 1
    assert counts["audio"] == 2
    assert counts["subtitle"] == 1
    assert counts["attachment"] == 1
    assert counts["attached_pic"] == 1


def test_vfr_detection_and_color_summary() -> None:
    stream = VideoStream(index=0, codec_name="h264", width=1280, height=720, pix_fmt="yuv420p", r_frame_rate="30/1", avg_frame_rate="25/1", fps=25.0, variable_frame_rate=True, color_transfer="arib-std-b67", is_hdr=True)
    assert stream.variable_frame_rate
    assert stream.is_hlg
    summary = stream.color_summary()
    assert summary["pix_fmt"] == "yuv420p"
    assert summary["is_hdr"] is True
    info = MediaInfo(path="x.mp4", video_streams=[stream])
    assert info.is_hdr
    assert info.primary_video is not None


def test_sar_display_width() -> None:
    stream = VideoStream(index=0, width=720, height=576, sample_aspect_ratio="16:15")
    assert stream.display_width() == 768
