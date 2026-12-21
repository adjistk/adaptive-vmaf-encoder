from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from avenc.cli.app import app
from avenc.core.batch_manager import BatchManager
from avenc.core.orchestrator import TaskOrchestrator
from avenc.models.encode_config import default_config
from avenc.paths import AppPaths

pytestmark = pytest.mark.integration
runner = CliRunner()


def _make_bars(ffmpeg_bin: str, out: Path, duration: float) -> Path:
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"smptebars=size=160x120:rate=15:duration={duration}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "16",
        "-pix_fmt",
        "yuv420p",
        "-colorspace",
        "smpte170m",
        str(out),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-2000:]
    return out


def test_batch_scan_excludes_output_directory(
    tmp_path: Path,
    real_diagnostics,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    manager = BatchManager(orchestrator)
    input_dir = tmp_path / "inputs"
    output_dir = input_dir / "output"
    output_dir.mkdir(parents=True)
    (input_dir / "a.mkv").write_bytes(b"a")
    (output_dir / "b.mkv").write_bytes(b"b")
    manager.orchestrator.paths.ensure()
    found = manager.scan(input_dir, exclude_dirs=[output_dir])
    names = [p.name for p in found]
    assert names == ["a.mkv"]
    default_found = manager.scan(input_dir)
    assert {p.name for p in default_found} == {"a.mkv", "b.mkv"}

    # 用户素材目录即使名为 temp/reports/state/logs 也不应按通用名称被跳过
    for sub in ("temp", "reports", "state", "logs", ".hidden"):
        (input_dir / sub).mkdir()
        (input_dir / sub / f"{sub}.mkv").write_bytes(b"x")
    rescanned = manager.scan(input_dir, exclude_dirs=[output_dir])
    assert {p.name for p in rescanned} == {
        "a.mkv",
        "temp.mkv",
        "reports.mkv",
        "state.mkv",
        "logs.mkv",
    }


def test_batch_isolates_failures_and_excludes_output_dir(
    tmp_path: Path,
    ffmpeg_bin: str,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    input_dir = tmp_path / "inputs"
    input_dir.mkdir()
    good = _make_bars(ffmpeg_bin, input_dir / "good 中文.mkv", 12)
    bad = input_dir / "bad.mkv"
    bad.write_bytes(b"this is not a media file" * 20)
    output_dir = input_dir / "output"
    output_dir.mkdir()
    # 输出目录中预先存在的媒体文件不得被再次作为输入
    shutil.copy2(good, output_dir / "already-there.mkv")
    data_dir = tmp_path / "data"
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "batch",
            str(input_dir),
            "--output",
            str(output_dir),
            "--encoder",
            platform_encoder,
            "--vmaf-backend",
            platform_vmaf_backend,
            "--json",
        ],
    )
    assert result.exit_code != 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    summary = payload["summary"]
    assert summary["total"] == 2  # good + bad，不包含 output/already-there.mkv
    assert summary["failed"] == 1
    assert summary["completed"] + summary["completed_with_warnings"] == 1
    assert summary["exit_code"] == result.exit_code
    tasks = payload["tasks"]
    assert len(tasks) == 2
    good_tasks = [t for t in tasks if Path(t["task"]["input_path"]).name.startswith("good")]
    bad_tasks = [t for t in tasks if Path(t["task"]["input_path"]).name == "bad.mkv"]
    assert len(good_tasks) == 1 and len(bad_tasks) == 1
    assert good_tasks[0]["status"] in ("completed", "completed_with_warnings")
    assert bad_tasks[0]["status"] == "failed"
    assert bad_tasks[0]["error"]["code"] in {"ffprobe_failed", "input_invalid"}
    # 单个失败不影响另一个任务的输出与状态持久化
    states = list((data_dir / "state" / "tasks").glob("*.json"))
    assert len(states) == 2
    output_path = Path(good_tasks[0]["task"]["output_path"])
    assert output_path.exists() and output_path.parent == output_dir
    from avenc.services.ffprobe import FFprobeService
    from avenc.services.process_runner import ProcessRunner

    info = FFprobeService(ProcessRunner(), executable=ffprobe_bin).probe(output_path)
    assert info.primary_video is not None and info.primary_video.codec_name in {"hevc", "av1"}
    # batch 汇总报告存在
    batch_report = Path(payload["batch_report_path"])
    assert batch_report.exists()
    report = json.loads(batch_report.read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    rows = report["rows"]
    assert len(rows) == 2
    failed_rows = [r for r in rows if r["status"] == "failed"]
    assert len(failed_rows) == 1
    assert failed_rows[0]["quality_satisfied"] is None
    assert failed_rows[0]["input_path"].endswith("bad.mkv")
    good_rows = [r for r in rows if r["status"] != "failed"]
    assert len(good_rows) == 1
    assert good_rows[0]["output_path"] == str(output_path)
