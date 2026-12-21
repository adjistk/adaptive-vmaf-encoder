from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from avenc.acceleration.capability_detector import run_capability_detection
from avenc.cli.app import app
from avenc.errors import AvencError
from avenc.models.encode_config import default_config
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.integration
runner = CliRunner()


def test_ffmpeg_service_info_and_capabilities(ffmpeg_bin: str) -> None:
    service = FFmpegService(ProcessRunner(), executable=ffmpeg_bin)
    info = service.info()
    assert info.version
    assert info.configuration
    encoders = service.list_encoders()
    filters = service.list_filters()
    assert "mpeg4" in encoders
    assert "testsrc2" in filters
    help_obj = service.encoder_help("mpeg4")
    assert help_obj is not None
    assert help_obj.supported_pixel_formats
    assert "qscale" in help_obj.options or "data_partitioning" in help_obj.options


def test_ffprobe_real_media_parse(ffmpeg_bin: str, ffprobe_bin: str, sample_video: Path) -> None:
    probe = FFprobeService(ProcessRunner(), executable=ffprobe_bin)
    info = probe.probe(sample_video)
    assert info.duration == pytest.approx(4.0, abs=0.5)
    primary = info.primary_video
    assert primary is not None
    assert primary.codec_name == "mpeg4"
    assert (primary.width, primary.height) == (320, 240)
    assert primary.fps == pytest.approx(30.0, abs=0.1)
    assert primary.pix_fmt == "yuv420p"
    assert primary.bit_depth == 8
    assert len(info.audio_streams) == 1
    assert info.audio_streams[0].codec_name == "aac"
    assert "mpeg4" in info.format_name or "matroska" in info.format_name


def test_ffprobe_missing_and_invalid(tmp_path: Path, ffprobe_bin: str) -> None:
    probe = FFprobeService(ProcessRunner(), executable=ffprobe_bin)
    with pytest.raises(AvencError) as missing:
        probe.probe(tmp_path / "nope.mkv")
    assert missing.value.code == "input_missing"
    bad = tmp_path / "bad.mkv"
    bad.write_bytes(b"this is not a media file" * 10)
    with pytest.raises(AvencError) as invalid:
        probe.probe(bad)
    assert invalid.value.code == "ffprobe_failed"
    assert invalid.value.exit_code == 5


def test_cli_inspect_bad_file_no_traceback(tmp_path: Path) -> None:
    bad = tmp_path / "bad.mkv"
    bad.write_bytes(b"not media")
    result = runner.invoke(app, ["--data-dir", str(tmp_path / "data"), "inspect", str(bad), "--json"])
    assert result.exit_code == 5
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "ffprobe_failed"
    assert "Traceback" not in result.output


def test_real_ffmpeg_nonzero_exit_and_failure_detail(tmp_path: Path, ffmpeg_bin: str) -> None:
    proc = ProcessRunner()
    log = tmp_path / "ffmpeg_err.log"
    result = proc.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-i",
            str(tmp_path / "missing_input.mkv"),
            "-f",
            "null",
            "-",
        ],
        stderr_log_path=log,
        timeout=30,
    )
    assert not result.ok
    assert result.returncode != 0
    assert result.command[0] == ffmpeg_bin
    assert log.exists() and log.stat().st_size > 0
    assert result.stderr_tail
    assert result.failure_category is not None


def test_real_ffmpeg_timeout_terminates_process(ffmpeg_bin: str) -> None:
    proc = ProcessRunner(terminate_grace_seconds=1.0)
    started = time.monotonic()
    result = proc.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-re",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=20",
            "-f",
            "null",
            "-",
        ],
        timeout=0.5,
    )
    elapsed = time.monotonic() - started
    assert result.timed_out
    assert not result.ok
    assert result.failure_category == "timeout"
    assert elapsed < 10


def test_real_ffmpeg_cancel_event(ffmpeg_bin: str) -> None:
    proc = ProcessRunner(terminate_grace_seconds=1.0)
    cancel = threading.Event()

    def trigger() -> None:
        time.sleep(0.4)
        cancel.set()

    thread = threading.Thread(target=trigger)
    thread.start()
    result = proc.run(
        [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-re",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=20",
            "-f",
            "null",
            "-",
        ],
        cancel_event=cancel,
        timeout=30,
    )
    thread.join()
    assert result.cancelled
    assert not result.ok


def test_doctor_real_schema_and_capabilities(ffmpeg_bin: str, ffprobe_bin: str) -> None:
    config = default_config()
    diag = run_capability_detection(
        config,
        ffmpeg_service=FFmpegService(ProcessRunner(), executable=ffmpeg_bin),
        ffprobe_service=FFprobeService(ProcessRunner(), executable=ffprobe_bin),
    )
    payload = diag.to_json_dict()
    for key in (
        "schema_version",
        "generated_at",
        "avenc_version",
        "status",
        "exit_code",
        "environment",
        "cuda",
        "videotoolbox",
        "encoders",
        "evaluators",
        "issues",
        "warnings",
    ):
        assert key in payload
    assert payload["schema_version"] == 1
    assert set(diag.encoders) == {"hevc_nvenc", "av1_nvenc", "hevc_videotoolbox"}
    assert set(diag.evaluators) == {"cpu", "cuda"}
    env = diag.environment
    assert env.ffmpeg_available and env.ffprobe_available
    assert env.ffmpeg_version
    assert diag.evaluators["cpu"].smoke_test is not None
    # 有真实 ffmpeg 且 CPU libvmaf 可用时，CPU smoke test 必须真实通过
    if env.ffmpeg_supports_libvmaf:
        assert diag.evaluators["cpu"].available
        assert diag.evaluators["cpu"].smoke_test is not None
        assert diag.evaluators["cpu"].smoke_test.ok
    # 每个不可用编码器都必须给出结构化原因
    for name, caps in diag.encoders.items():
        if not caps.available:
            assert caps.reason, f"{name} 不可用但缺少原因"
    assert diag.exit_code in (0, 3, 4, 10)
    if diag.status == "ok":
        assert diag.exit_code == 0
    elif diag.status == "partial":
        assert diag.exit_code == 10
