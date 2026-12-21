from __future__ import annotations

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from avenc import __version__
from avenc.cli.app import app

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "doctor" in result.output
    assert "avenc" in result.output


def test_doctor_help() -> None:
    result = runner.invoke(app, ["doctor", "--help"])
    assert result.exit_code == 0
    # GitHub Actions 下 Typer 会强制输出 ANSI 样式，"--json" 可能被转义序列拆开
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--json" in plain


def test_version_command() -> None:
    result = runner.invoke(app, ["version", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["version"] == __version__
    assert payload["name"] == "avenc"


def test_doctor_json_when_ffmpeg_missing(monkeypatch, tmp_path: Path) -> None:
    # 显式指向不存在的可执行文件，模拟 FFmpeg/FFprobe 缺失且不泄漏 traceback
    monkeypatch.setenv("AVENC_FFMPEG", str(tmp_path / "no_ffmpeg.exe"))
    monkeypatch.setenv("AVENC_FFPROBE", str(tmp_path / "no_ffprobe.exe"))
    monkeypatch.setenv("AVENC_DATA_DIR", str(tmp_path / "data"))
    result = runner.invoke(app, ["doctor", "--json"])
    # 严重缺失：exit code 3（环境问题），stdout 必须是合法 JSON
    assert result.exit_code == 3, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["status"] == "severe"
    assert payload["environment"]["ffmpeg_available"] is False
    assert payload["environment"]["ffprobe_available"] is False
    assert "Traceback" not in result.output
    assert any("FFmpeg" in item or "ffmpeg" in item for item in payload["issues"])


def test_bad_config_exit_code_and_json_error(tmp_path: Path) -> None:
    bad = tmp_path / "config.yaml"
    bad.write_text("quality:\n  target_vmaf: 200\n", encoding="utf-8")
    result = runner.invoke(
        app, ["--data-dir", str(tmp_path / "data"), "--config", str(bad), "doctor", "--json"]
    )
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "config_invalid"
    assert "target_vmaf" in payload["error"]["message"]


def test_missing_config_path_reports_config_not_found(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "data"),
            "--config",
            str(tmp_path / "nope.yaml"),
            "doctor",
            "--json",
        ],
    )
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "config_not_found"


def test_invalid_vmaf_backend_usage_human_output(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AVENC_FFMPEG", str(tmp_path / "no_ffmpeg.exe"))
    monkeypatch.setenv("AVENC_FFPROBE", str(tmp_path / "no_ffprobe.exe"))
    monkeypatch.setenv("AVENC_DATA_DIR", str(tmp_path / "data"))
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 3
    assert "ffmpeg" in result.output.lower()
