from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from avenc.models.encode_config import AppConfig, default_config
from avenc.paths import AppPaths

# 让测试可以直接导入 avenc（editable 安装下也可用，但保留以防未安装场景）
SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture()
def app_paths(tmp_path: Path) -> AppPaths:
    paths = AppPaths.from_root(tmp_path / "avenc_data")
    paths.ensure()
    return paths


@pytest.fixture()
def config() -> AppConfig:
    return default_config()


@pytest.fixture()
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("AVENC_FFMPEG", "AVENC_FFPROBE", "AVENC_DATA_DIR", "AVENC_CONFIG"):
        monkeypatch.delenv(key, raising=False)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    # 没有 ffmpeg 时自动跳过 integration 测试；硬件测试由测试自身按能力跳过
    marker = config.getoption("-m") or ""
    if "integration" in marker or "hardware" in marker:
        return
    has_ffmpeg = bool(os.environ.get("AVENC_FFMPEG")) or bool(
        __import__("shutil").which("ffmpeg")
    )
    if not has_ffmpeg:
        skip_integration = pytest.mark.skip(reason="ffmpeg not available on PATH")
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(skip_integration)
