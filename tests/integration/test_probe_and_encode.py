from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from avenc.cli.app import app
from avenc.errors import AvencError
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.output_manager import run_decode_checks
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.integration
runner = CliRunner()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _encode_args(
    data_dir: Path,
    input_path: Path,
    output_dir: Path,
    encoder: str,
    backend: str,
    *extra: str,
) -> list[str]:
    return [
        "--data-dir",
        str(data_dir),
        "encode",
        str(input_path),
        "--output-dir",
        str(output_dir),
        "--encoder",
        encoder,
        "--vmaf-backend",
        backend,
        "--json",
        *extra,
    ]


def test_encode_single_file_preserves_streams_and_input(
    tmp_path: Path,
    sample_av_video: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    input_path = tmp_path / "in" / sample_av_video.name
    input_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(sample_av_video, input_path)
    hash_before = _sha256(input_path)
    output_dir = tmp_path / "out"
    data_dir = tmp_path / "data"
    result = runner.invoke(
        app,
        _encode_args(data_dir, input_path, output_dir, platform_encoder, platform_vmaf_backend),
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["status"] in ("completed", "completed_with_warnings")
    record = payload["record"]
    assert "encoded" in record["completed_phases"]
    assert record["output_validation"]["checks"]["failures"] == []
    output_path = Path(payload["task"]["output_path"])
    assert output_path.exists() and output_path.stat().st_size > 0
    # 输入文件在编码前后哈希不变
    assert _sha256(input_path) == hash_before
    # 默认不覆盖输入，不残留临时文件
    assert input_path.exists()
    assert not list(output_path.parent.glob(f"{output_path.stem}.partial.*"))

    probe = FFprobeService(ProcessRunner(), executable=ffprobe_bin)
    out_info = probe.probe(output_path)
    in_info = probe.probe(input_path)
    primary = out_info.primary_video
    assert primary is not None
    expected_codec = "hevc" if "hevc" in platform_encoder else "av1"
    assert primary.codec_name == expected_codec
    assert (primary.width, primary.height) == (320, 180)
    assert primary.fps == pytest.approx(30.0, abs=0.1)
    assert primary.pix_fmt == "yuv420p"
    assert primary.bit_depth == 8
    assert primary.color_transfer == in_info.primary_video.color_transfer
    assert [a.codec_name for a in out_info.audio_streams] == ["aac"]
    assert [s.codec_name for s in out_info.subtitle_streams] == ["subrip"]
    assert out_info.tags.get("title") == "Test 测试"
    # 报告与事件日志存在
    assert payload["report_path"] and Path(payload["report_path"]).exists()
    event_files = list((data_dir / "state" / "events").glob("*.jsonl"))
    assert event_files
    assert payload["task"]["sample_proxy_note"]


def test_encode_rotated_video_bakes_orientation_consistently(
    tmp_path: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    """带旋转元数据的输入：全流程统一自动旋转，输出有效分辨率与输入一致且不带旋转标记。"""
    asset = Path(__file__).resolve().parents[1] / "assets" / "media" / "rotated_90_h264.mp4"
    input_path = tmp_path / "in" / asset.name
    input_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(asset, input_path)
    hash_before = _sha256(input_path)
    output_dir = tmp_path / "out"
    data_dir = tmp_path / "data"
    result = runner.invoke(
        app,
        _encode_args(data_dir, input_path, output_dir, platform_encoder, platform_vmaf_backend),
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["status"] == "completed_with_warnings"
    assert payload["record"]["output_validation"]["checks"]["failures"] == []
    assert _sha256(input_path) == hash_before

    probe = FFprobeService(ProcessRunner(), executable=ffprobe_bin)
    in_info = probe.probe(input_path)
    out_info = probe.probe(Path(payload["task"]["output_path"]))
    in_video = in_info.primary_video
    out_video = out_info.primary_video
    assert in_video is not None and out_video is not None
    assert abs(in_video.rotation) == pytest.approx(90.0)
    assert out_video.rotation == 0.0
    assert in_video.effective_resolution() == (240, 320)
    assert out_video.effective_resolution() == (240, 320)
    assert (out_video.width, out_video.height) == (240, 320)


def test_existing_output_not_overwritten_by_default(
    tmp_path: Path,
    sample_av_video: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    output = tmp_path / "out" / "existing.mkv"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"precious-existing-output")
    result = runner.invoke(
        app,
        _encode_args(
            tmp_path / "data",
            sample_av_video,
            output.parent,
            platform_encoder,
            platform_vmaf_backend,
            "--output",
            str(output),
        ),
    )
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "output_exists"
    assert output.read_bytes() == b"precious-existing-output"


def test_overwrite_replaces_existing_only_after_validation(
    tmp_path: Path,
    sample_av_video: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    output = tmp_path / "out" / "replace-me.mkv"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"old-content")
    result = runner.invoke(
        app,
        _encode_args(
            tmp_path / "data",
            sample_av_video,
            output.parent,
            platform_encoder,
            platform_vmaf_backend,
            "--output",
            str(output),
            "--overwrite",
        ),
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert output.read_bytes()[:1] != b"o" or output.stat().st_size > 1000
    info = FFprobeService(ProcessRunner(), executable=ffprobe_bin).probe(output)
    assert info.primary_video is not None
    assert not list(output.parent.glob("*.backup.*"))


def test_encode_dry_run_no_state_or_output_changes(
    tmp_path: Path,
    sample_av_video: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir(parents=True)
    existing = output_dir / "existing.mkv"
    existing.write_bytes(b"old-content")
    data_dir = tmp_path / "data"
    result = runner.invoke(
        app,
        _encode_args(
            data_dir,
            sample_av_video,
            output_dir,
            platform_encoder,
            platform_vmaf_backend,
            "--output",
            str(existing),
            "--dry-run",
        ),
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["mode"] == "dry_run"
    assert payload["state_modified"] is False
    assert payload["output_exists"] is True
    assert payload["output_path"] == str(existing.resolve())
    assert any("output_exists" in w for w in payload["warnings"])
    assert existing.read_bytes() == b"old-content"
    assert list(output_dir.iterdir()) == [existing]
    assert not any(p.is_file() for p in data_dir.rglob("*"))


def test_inspect_expanded_and_range_are_read_only(
    tmp_path: Path,
    sample_av_video: Path,
) -> None:
    data_dir = tmp_path / "data"
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "inspect",
            str(sample_av_video),
            "--expanded",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    preview = payload["sampling_preview"]
    assert set(preview) >= {"search", "verification", "expanded", "source_fingerprint"}
    assert preview["expanded"]["n_subsample"] == 1
    assert len(preview["expanded"]["plan_fingerprint"]) == 64
    assert not any(p.is_file() for p in data_dir.rglob("*"))
    range_result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "inspect",
            str(sample_av_video),
            "--start",
            "00:00:05",
            "--duration",
            "3",
            "--json",
        ],
    )
    assert range_result.exit_code == 0, range_result.output
    range_payload = json.loads(range_result.output)["range"]
    assert range_payload["start_seconds"] == 5.0
    assert range_payload["duration_seconds"] == 3.0
    assert range_payload["video_packets"] > 0
    assert range_payload["video_bytes"] > 0
    assert range_payload["avg_bitrate_kbps"] > 0
    assert range_payload["truncated_to_media_end"] is False
    bad_time = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "inspect", str(sample_av_video), "--start", "abc", "--json"],
    )
    assert bad_time.exit_code == 2
    assert json.loads(bad_time.output)["error"]["code"] == "invalid_argument"
    beyond = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "inspect",
            str(sample_av_video),
            "--start",
            "999",
            "--duration",
            "2",
            "--json",
        ],
    )
    assert beyond.exit_code == 5
    assert json.loads(beyond.output)["error"]["code"] == "input_invalid"


def test_decode_checks_real_and_corrupt(
    tmp_path: Path,
    sample_av_video: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> None:
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc, executable=ffmpeg_bin)
    probe = FFprobeService(proc, executable=ffprobe_bin)
    duration = probe.probe(sample_av_video).duration
    good = run_decode_checks(proc, ffmpeg, sample_av_video, duration, [0.0, 0.5, 0.95])
    assert len(good) == 3
    assert all(item.ok for item in good)
    corrupt = tmp_path / "corrupt.mkv"
    corrupt.write_bytes(b"not a valid video stream" * 50)
    bad = run_decode_checks(proc, ffmpeg, corrupt, 5.0, [0.0, 0.5])
    assert all(not item.ok for item in bad)
    with pytest.raises(AvencError):
        probe.probe(corrupt)
