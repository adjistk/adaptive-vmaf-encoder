"""macOS Apple Silicon VideoToolbox 硬件验收测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from avenc.acceleration.capability_detector import run_capability_detection
from avenc.encoders.base import encode_adapter_factory
from avenc.models.encode_config import EncodeConfig, default_config
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.hardware


def test_macos_videotoolbox_hevc_and_cpu_vmaf() -> None:
    diag = run_capability_detection(default_config())
    env = diag.environment
    if env.platform_type != "macos_apple_silicon":
        pytest.skip(f"需要 macOS Apple Silicon ARM64（当前 platform_type={env.platform_type}）")
    assert env.is_arm64
    vt = diag.videotoolbox
    assert vt is not None
    assert vt.encoder_present
    assert vt.qscale_option_detected, vt.reasons
    assert vt.libvmaf_cpu_available
    caps = diag.encoders["hevc_videotoolbox"]
    assert caps.available, caps.reason
    assert caps.smoke_test is not None and caps.smoke_test.ok
    cpu = diag.evaluators["cpu"]
    assert cpu.available
    assert cpu.smoke_test is not None and cpu.smoke_test.ok
    assert not diag.evaluators["cuda"].available
    assert diag.exit_code == 0
    assert diag.status == "ok"


def test_videotoolbox_adapter_generates_valid_mp4(tmp_path: Path) -> None:
    config = default_config()
    diag = run_capability_detection(config)
    env = diag.environment
    if env.platform_type != "macos_apple_silicon":
        pytest.skip(f"需要 macOS Apple Silicon ARM64（当前 platform_type={env.platform_type}）")
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc)
    probe = FFprobeService(proc)
    adapter = encode_adapter_factory("hevc_videotoolbox", config, ffmpeg)
    adapter._help = ffmpeg.encoder_help("hevc_videotoolbox")  # noqa: SLF001
    encode_cfg = EncodeConfig(
        encoder="hevc_videotoolbox",
        pix_fmt="nv12",
        source_pix_fmt="yuv420p",
        bit_depth=8,
        output_extension="mp4",
        container_format="mp4",
        video_only=True,
    )
    video_args = adapter.build_video_args(encode_cfg, adapter.initial_quality())
    assert "-tag:v" in video_args and "hvc1" in video_args
    output = tmp_path / "vt.mp4"
    command = [
        ffmpeg.executable or "ffmpeg",
        *ffmpeg.build_base_args(),
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=30:duration=2",
        "-an",
        "-sn",
        "-dn",
        *video_args,
        "-frames:v",
        "60",
        str(output),
    ]
    result = proc.run(command, timeout=120)
    assert result.ok, result.stderr_tail[-2000:]
    info = probe.probe(output)
    assert info.primary_video is not None
    assert info.primary_video.codec_name == "hevc"
    assert info.primary_video.pix_fmt in {"nv12", "yuv420p"}
    # MKV 容器不得无条件添加 hvc1
    mkv_cfg = encode_cfg.model_copy(update={"output_extension": "mkv", "container_format": "matroska"})
    mkv_args = adapter.build_video_args(mkv_cfg, adapter.initial_quality())
    assert "-tag:v" not in mkv_args
