from __future__ import annotations

from pathlib import Path

import pytest

from avenc.errors import AvencError, EvaluatorError
from avenc.evaluators.base import VmafRequest
from avenc.evaluators.libvmaf_cpu import LibVmafCpuEvaluator
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.output_manager import run_decode_checks
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.integration

ASSET_DIR = Path(__file__).resolve().parents[1] / "assets" / "media"


def test_fixed_assets_probe_properties(ffmpeg_bin: str, ffprobe_bin: str) -> None:
    proc = ProcessRunner()
    probe = FFprobeService(proc, executable=ffprobe_bin)
    h264 = probe.probe(ASSET_DIR / "sdr_h264_avc.mkv")
    assert h264.primary_video is not None
    assert h264.primary_video.codec_name == "h264"
    assert h264.primary_video.bit_depth == 8
    assert h264.tags.get("title") == "AVENC SDR H.264 Test Asset"

    hevc = probe.probe(ASSET_DIR / "sdr_hevc.mp4")
    assert hevc.primary_video is not None and hevc.primary_video.codec_name == "hevc"
    assert hevc.audio_streams and hevc.duration == pytest.approx(5.0, abs=0.2)

    ten_bit = probe.probe(ASSET_DIR / "hevc_10bit_sdr.mkv")
    assert ten_bit.primary_video is not None
    assert ten_bit.primary_video.codec_name == "hevc"
    assert ten_bit.primary_video.pix_fmt == "yuv420p10le"
    assert ten_bit.primary_video.bit_depth == 10

    vfr = probe.probe(ASSET_DIR / "vfr_h264.mp4")
    assert vfr.primary_video is not None
    assert vfr.primary_video.variable_frame_rate is True

    multi = probe.probe(ASSET_DIR / "多音轨 字幕 章节.mkv")
    assert len(multi.audio_streams) == 2
    assert len(multi.subtitle_streams) == 1
    assert multi.subtitle_streams[0].codec_name == "subrip"
    assert len(multi.chapters) == 2
    assert multi.tags.get("title") == "AVENC Multi-stream 多音轨 测试"
    assert [a.language for a in multi.audio_streams] == ["eng", "chi"]

    short = probe.probe(ASSET_DIR / "short_2s.mp4")
    assert short.duration == pytest.approx(2.0, abs=0.2)
    assert short.primary_video is not None and short.primary_video.bit_depth == 8

    px = probe.probe(ASSET_DIR / "incompatible_bgr24.avi")
    assert px.primary_video is not None and px.primary_video.pix_fmt == "bgr24"

    with pytest.raises(AvencError) as corrupt:
        probe.probe(ASSET_DIR / "corrupt_not_media.mkv")
    assert corrupt.value.code == "ffprobe_failed"

    truncated = probe.probe(ASSET_DIR / "truncated_decode_fail.mkv")
    ffmpeg = FFmpegService(proc, executable=ffmpeg_bin)
    checks = run_decode_checks(proc, ffmpeg, Path(truncated.path), truncated.duration, [0.0, 0.5])
    assert checks and not all(check.ok for check in checks)


def test_rotated_asset_reports_display_rotation(ffprobe_bin: str) -> None:
    probe = FFprobeService(ProcessRunner(), executable=ffprobe_bin)
    info = probe.probe(ASSET_DIR / "rotated_90_h264.mp4")
    video = info.primary_video
    assert video is not None
    assert abs(video.rotation) == pytest.approx(90.0)
    assert (video.width, video.height) == (320, 240)
    assert video.effective_resolution() == (240, 320)
    assert video.effective_display_width() == 240


def test_cpu_vmaf_rejects_fixed_incompatible_asset(
    ffmpeg_bin: str, ffprobe_bin: str
) -> None:
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc, executable=ffmpeg_bin)
    probe = FFprobeService(proc, executable=ffprobe_bin)
    filter_help = ffmpeg.filter_help("libvmaf")
    if filter_help is None:
        pytest.skip("当前 FFmpeg 构建不包含 CPU libvmaf 滤镜")
    evaluator = LibVmafCpuEvaluator(proc, ffmpeg, probe)
    evaluator._filter_help = filter_help  # noqa: SLF001
    asset = ASSET_DIR / "incompatible_bgr24.avi"
    log_path = ASSET_DIR.parent / "_should_not_be_written.json"
    try:
        with pytest.raises(EvaluatorError) as excinfo:
            evaluator.evaluate(
                VmafRequest(
                    reference_path=str(asset),
                    distorted_path=str(asset),
                    log_path=str(log_path),
                    n_subsample=1,
                    timeout=60,
                )
            )
        assert excinfo.value.code == "vmaf_pixel_format_unsupported"
        assert not log_path.exists()
    finally:
        log_path.unlink(missing_ok=True)
