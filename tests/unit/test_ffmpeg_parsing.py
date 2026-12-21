from __future__ import annotations

import json
from pathlib import Path

import pytest

from avenc.errors import AvencError, InputError
from avenc.services.ffmpeg import (
    parse_encoder_help,
    parse_encoders_output,
    parse_filter_help,
    parse_filters_output,
    parse_hwaccels_output,
    parse_options_block,
)
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessResult

ENCODER_HELP_SAMPLE = """Encoder hevc_nvenc [NVIDIA NVENC hevc encoder]:
    General capabilities: dr1 delay hardware
    Threading capabilities: none
    Supported hardware devices: cuda cuda d3d11va d3d11va
    Supported pixel formats: yuv420p nv12 p010le yuv444p p016le nv16 p210le p216le
hevc_nvenc AVOptions:
  -preset            <int>        E..V....... Set the encoding preset (from 0 to 18) (default p4)
     default         0            E..V.......
     p6              17           E..V....... slower (better quality)
     p7              18           E..V....... slowest (best quality)
  -tune              <int>        E..V....... Set the encoding tuning info (from 1 to 5) (default hq)
     hq              1            E..V....... High quality
  -rc                <int>        E..V....... Override the preset rate-control (from -1 to INT_MAX) (default -1)
     constqp         0            E..V.......
     vbr             1            E..V.......
     cbr             2            E..V.......
  -cq                <float>      E..V....... Set target quality level (0 to 51, 0 means automatic) for constant quality mode in VBR rate control (from 0 to 51) (default 0)
  -multipass         <int>        E..V....... Set the multipass encoding (from 0 to 2) (default disabled)
     disabled        0            E..V.......
     qres            1            E..V.......
     fullres         2            E..V.......
  -spatial-aq        <boolean>    E..V....... set to 1 to enable Spatial AQ (default false)
  -temporal-aq       <boolean>    E..V....... set to 1 to enable Temporal AQ (default false)
  -aq-strength       <int>        E..V....... AQ strength scale is from 1 (low) - 15 (aggressive) (from 1 to 15) (default 8)
  -rc-lookahead      <int>        E..V....... Number of frames to look ahead for rate-control (from 0 to INT_MAX) (default 0)
"""

FILTER_HELP_SAMPLE = """Filter libvmaf
  Calculate the VMAF between two video streams.
    Inputs:
       #0: main (video)
       #1: reference (video)
    Outputs:
       #0: default (video)
libvmaf AVOptions:
   log_path          <string>     ..FV....... Set the file path to be used to write log.
   log_fmt           <string>     ..FV....... Set the format of the log (csv, json, xml, or sub). (default "xml")
   pool              <string>     ..FV....... Set the pool method to be used for computing vmaf.
   n_threads         <int>        ..FV....... Set number of threads to be used when computing vmaf. (from 0 to UINT32_MAX) (default 0)
   n_subsample       <int>        ..FV....... Set interval for frame subsampling used when computing vmaf. (from 1 to UINT32_MAX) (default 1)
   model             <string>     ..FV....... Set the model to be used for computing vmaf. (default "version=vmaf_v0.6.1")
framesync AVOptions:
   eof_action        <int>        ..FV....... Action to take when encountering EOF from secondary input (from 0 to 2) (default repeat)
     repeat          0            ..FV....... Repeat the previous frame.
     endall          1            ..FV....... End both streams.
   shortest          <boolean>    ..FV....... force termination when the shortest input terminates (default false)
"""


def test_parse_encoder_help_options_and_enums() -> None:
    help_obj = parse_encoder_help("hevc_nvenc", ENCODER_HELP_SAMPLE)
    assert help_obj.description == "NVIDIA NVENC hevc encoder"
    assert "hardware" in help_obj.general_capabilities
    assert help_obj.supported_hardware_devices == ["cuda", "d3d11va"]
    assert "p010le" in help_obj.supported_pixel_formats
    assert help_obj.has_option("spatial-aq")
    assert help_obj.has_option("temporal-aq")
    assert help_obj.has_option("rc-lookahead")
    assert not help_obj.has_option("not-an-option")
    preset = help_obj.options["preset"]
    assert preset.type == "int"
    assert preset.default == "p4"
    assert {"default", "p6", "p7"} <= set(preset.enum_values)
    cq = help_obj.options["cq"]
    assert cq.min_value == 0.0 and cq.max_value == 51.0
    assert help_obj.options["multipass"].enum_values["fullres"]


def test_parse_filter_help_excludes_framesync_but_keeps_options() -> None:
    help_obj = parse_filter_help("libvmaf", FILTER_HELP_SAMPLE)
    assert help_obj.description.startswith("Calculate the VMAF")
    assert help_obj.has_option("log_path")
    assert help_obj.has_option("log_fmt")
    assert help_obj.has_option("n_subsample")
    assert help_obj.has_option("model")
    assert not help_obj.has_option("eof_action")
    assert not help_obj.has_option("shortest")


def test_parse_option_block_enum_lines() -> None:
    opts = parse_options_block(
        [
            "  -rc <int> E..V....... Override rate control (from -1 to INT_MAX) (default -1)",
            "     vbr 1 E..V.......",
            "     cbr 2 E..V.......",
        ]
    )
    assert opts["rc"].enum_values == {"vbr": "1", "cbr": "2"}


def test_parse_encoders_output_ignores_headers() -> None:
    text = """Encoders:
 V..... = Video
 ------
 V....D hevc_nvenc           NVIDIA NVENC hevc encoder (codec hevc)
 V....D av1_nvenc            NVIDIA NVENC av1 encoder (codec av1)
 A....D aac                  AAC (Advanced Audio Coding)
"""
    encoders = parse_encoders_output(text)
    assert set(encoders) == {"hevc_nvenc", "av1_nvenc", "aac"}
    assert "NVIDIA NVENC hevc" in encoders["hevc_nvenc"]


def test_parse_filters_output() -> None:
    text = """Filters:
  T.. = Timeline support
 ... libvmaf           VV->V      Calculate the VMAF between two video streams.
 ..C scale_cuda       V->V       GPU accelerated video resizer
 TSC overlay          VV->V      Overlay a video source on top of the input.
"""
    filters = parse_filters_output(text)
    assert set(filters) == {"libvmaf", "scale_cuda", "overlay"}
    assert "Calculate the VMAF" in filters["libvmaf"]


def test_parse_hwaccels() -> None:
    text = "Hardware acceleration methods:\ncuda\nvaapi\ndxva2\n"
    assert parse_hwaccels_output(text) == ["cuda", "vaapi", "dxva2"]


class _StdoutRunner:
    def __init__(self, stdout: str, returncode: int = 0, *, timed_out: bool = False) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.timed_out = timed_out
        self.commands: list[list[str]] = []

    def run(self, command: list[str], **kwargs: object) -> ProcessResult:
        self.commands.append(command)
        return ProcessResult(
            command=command,
            returncode=self.returncode,
            stdout=self.stdout,
            timed_out=self.timed_out,
        )


def test_ffprobe_count_video_packets_and_frames(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mkv"
    clip.write_bytes(b"x")
    runner = _StdoutRunner("149\n")
    probe = FFprobeService(runner, executable="ffprobe")  # type: ignore[arg-type]
    assert probe.count_video_packets(clip) == 149
    assert probe.count_video_frames(clip) == 149
    assert "-count_packets" in runner.commands[0]
    assert "stream=nb_read_packets" in runner.commands[0]
    assert "-count_frames" in runner.commands[1]
    assert "stream=nb_read_frames" in runner.commands[1]

    probe_na = FFprobeService(_StdoutRunner("N/A\n"), executable="ffprobe")  # type: ignore[arg-type]
    assert probe_na.count_video_packets(clip) is None
    probe_failed = FFprobeService(_StdoutRunner("149\n", returncode=1), executable="ffprobe")  # type: ignore[arg-type]
    assert probe_failed.count_video_frames(clip) is None


def test_ffprobe_count_strict_errors(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mkv"
    clip.write_bytes(b"x")

    probe_missing = FFprobeService(_StdoutRunner(""), executable="ffprobe")  # type: ignore[arg-type]
    probe_missing.executable = None
    with pytest.raises(AvencError) as excinfo:
        probe_missing.count_video_packets(clip, strict=True)
    assert excinfo.value.code == "ffprobe_missing"
    assert probe_missing.count_video_packets(clip) is None

    probe = FFprobeService(_StdoutRunner("149\n"), executable="ffprobe")  # type: ignore[arg-type]
    with pytest.raises(InputError) as excinfo:
        probe.count_video_frames(tmp_path / "missing.mkv", strict=True)
    assert excinfo.value.code == "input_missing"

    probe_timeout = FFprobeService(_StdoutRunner("", timed_out=True), executable="ffprobe")  # type: ignore[arg-type]
    with pytest.raises(AvencError) as excinfo:
        probe_timeout.count_video_packets(clip, strict=True)
    assert excinfo.value.code == "process_timeout"
    assert probe_timeout.count_video_packets(clip) is None

    probe_failed = FFprobeService(_StdoutRunner("149\n", returncode=1), executable="ffprobe")  # type: ignore[arg-type]
    with pytest.raises(AvencError) as excinfo:
        probe_failed.count_video_frames(clip, strict=True)
    assert excinfo.value.code == "ffprobe_failed"


def test_ffprobe_probe_with_packet_count(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mkv"
    clip.write_bytes(b"x")
    payload = {
        "format": {"format_name": "matroska,webm", "duration": "5.0"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "ffv1",
                "width": 320,
                "height": 240,
                "pix_fmt": "yuv420p",
                "r_frame_rate": "30/1",
                "avg_frame_rate": "30/1",
                "nb_read_packets": "149",
                "disposition": {"attached_pic": 0},
            }
        ],
    }
    runner = _StdoutRunner(json.dumps(payload))
    probe = FFprobeService(runner, executable="ffprobe")  # type: ignore[arg-type]
    info, packets = probe.probe_with_packet_count(clip)
    assert packets == 149
    assert info.primary_video is not None
    assert info.primary_video.codec_name == "ffv1"
    assert "-count_packets" in runner.commands[0]
    assert "-show_streams" in runner.commands[0]

    payload["streams"][0]["nb_read_packets"] = "N/A"
    probe_na = FFprobeService(_StdoutRunner(json.dumps(payload)), executable="ffprobe")  # type: ignore[arg-type]
    _, packets_na = probe_na.probe_with_packet_count(clip)
    assert packets_na is None
