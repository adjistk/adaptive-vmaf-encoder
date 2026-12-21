from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from avenc.cli.app import app
from avenc.cli.commands import _apply_quality_overrides
from avenc.errors import ConfigError
from avenc.models.encode_config import default_config

runner = CliRunner()


def test_quality_overrides_applied_and_validated() -> None:
    cfg = default_config()
    _apply_quality_overrides(cfg, target_vmaf=97.5, tolerance=0.5, p5_minimum=92.0)
    assert cfg.quality.target_vmaf == 97.5
    assert cfg.quality.tolerance == 0.5
    assert cfg.quality.p5_minimum == 92.0


def test_invalid_quality_overrides_rejected_with_config_exit(tmp_path: Path) -> None:
    src = tmp_path / "dummy.mkv"
    src.write_bytes(b"x")
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "data"),
            "encode",
            str(src),
            "--dry-run",
            "--target-vmaf",
            "150",
            "--json",
        ],
    )
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "config_invalid"
    batch_result = runner.invoke(
        app,
        [
            "--data-dir",
            str(tmp_path / "data2"),
            "batch",
            str(tmp_path),
            "--target-vmaf",
            "150",
            "--json",
        ],
    )
    assert batch_result.exit_code == 2, batch_result.output
    assert json.loads(batch_result.output)["error"]["code"] == "config_invalid"
    # 直接调用 helper 时也不允许越界值（不会漏出 Pydantic traceback）
    cfg = default_config()
    try:
        _apply_quality_overrides(cfg, target_vmaf="bad", tolerance=None, p5_minimum=None)  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001
        assert isinstance(exc, ConfigError)
    else:  # pragma: no cover - Pydantic 应拒绝
        raise AssertionError("非法类型应被拒绝")
