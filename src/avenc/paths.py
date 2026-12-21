"""运行时目录与路径策略。

默认使用 platformdirs 定位用户数据目录 / 配置目录；测试或用户显式指定数据目录时
使用 ``from_root`` 或 ``AVENC_DATA_DIR`` 环境变量。

目录结构::

    <data_dir>/
      state/tasks/<task_id>.json
      state/cq_cache/<cache_key>.json
      state/events/<date>.jsonl
      state/locks/
      temp/samples/<source_fingerprint>/
      temp/encodes/<task_id>/
      reports/summary.csv
      reports/anomalies.csv
      reports/anomalies/<task_id>.json
      reports/tasks/<task_id>.json
      logs/<task_id>/*.log
"""

from __future__ import annotations

import os
from pathlib import Path

from platformdirs import user_config_dir, user_data_dir

from avenc import APP_NAME

ENV_DATA_DIR = "AVENC_DATA_DIR"
ENV_CONFIG_DIR = "AVENC_CONFIG_DIR"
ENV_CONFIG_FILE = "AVENC_CONFIG"


class AppPaths:
    """应用运行时目录集合。"""

    def __init__(self, data_dir: Path, config_dir: Path | None = None) -> None:
        self.data_dir = data_dir.resolve()
        self.config_dir = (config_dir or Path(user_config_dir("avenc", APP_NAME))).resolve()
        self.state_dir = self.data_dir / "state"
        self.tasks_dir = self.state_dir / "tasks"
        self.cache_dir = self.state_dir / "cq_cache"
        self.events_dir = self.state_dir / "events"
        self.locks_dir = self.state_dir / "locks"
        self.temp_dir = self.data_dir / "temp"
        self.samples_dir = self.temp_dir / "samples"
        self.encodes_dir = self.temp_dir / "encodes"
        self.reports_dir = self.data_dir / "reports"
        self.anomalies_dir = self.reports_dir / "anomalies"
        self.task_reports_dir = self.reports_dir / "tasks"
        self.logs_dir = self.data_dir / "logs"

    @classmethod
    def default(cls, data_dir: Path | None = None, config_dir: Path | None = None) -> AppPaths:
        if data_dir is None:
            env_data = os.environ.get(ENV_DATA_DIR)
            if env_data:
                data_dir = Path(env_data)
            else:
                data_dir = Path(user_data_dir("avenc", APP_NAME))
        if config_dir is None:
            env_cfg = os.environ.get(ENV_CONFIG_DIR)
            config_dir = Path(env_cfg) if env_cfg else Path(user_config_dir("avenc", APP_NAME))
        return cls(data_dir=data_dir, config_dir=config_dir)

    @classmethod
    def from_root(cls, root: Path) -> AppPaths:
        """测试用：在单一根目录下建立 state/temp/reports。"""
        return cls(data_dir=root, config_dir=root / "config")

    def ensure(self) -> None:
        for directory in (
            self.state_dir,
            self.tasks_dir,
            self.cache_dir,
            self.events_dir,
            self.locks_dir,
            self.temp_dir,
            self.samples_dir,
            self.encodes_dir,
            self.reports_dir,
            self.anomalies_dir,
            self.task_reports_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    # ---- 具体文件路径 ----
    def task_path(self, task_id: str) -> Path:
        return self.tasks_dir / f"{task_id}.json"

    def cache_path(self, cache_key: str) -> Path:
        return self.cache_dir / f"{cache_key}.json"

    def event_path_for_date(self, date_str: str) -> Path:
        return self.events_dir / f"{date_str}.jsonl"

    def sample_dir(self, source_fingerprint: str) -> Path:
        return self.samples_dir / source_fingerprint

    def encode_dir(self, task_id: str) -> Path:
        return self.encodes_dir / task_id

    def log_dir(self, task_id: str) -> Path:
        return self.logs_dir / task_id

    def anomaly_report_path(self, task_id: str) -> Path:
        return self.anomalies_dir / f"{task_id}.json"

    def task_report_path(self, task_id: str) -> Path:
        return self.task_reports_dir / f"{task_id}.json"

    def default_config_file(self) -> Path:
        return self.config_dir / "config.yaml"

    def lock_path(self, name: str) -> Path:
        return self.locks_dir / f"{name}.lock"

    def summary_csv_path(self) -> Path:
        return self.reports_dir / "summary.csv"

    def anomalies_csv_path(self) -> Path:
        return self.reports_dir / "anomalies.csv"
