"""原子 JSON 读写与任务存储。"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from avenc.errors import TaskError
from avenc.models.task import TaskRecord, migrate_task_data


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _fsync_directory(path.parent)


def _fsync_directory(directory: Path) -> None:
    # POSIX 上 fsync 目录保证 rename 持久化；Windows 不支持打开目录句柄，忽略即可。
    if os.name != "posix":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> None:
    """原子写入 JSON：同目录临时文件 -> flush -> fsync -> os.replace。"""
    try:
        text = json.dumps(data, ensure_ascii=False, indent=indent, default=str) + "\n"
    except (TypeError, ValueError) as exc:
        raise TaskError("state_write_failed", f"JSON 序列化失败：{exc}") from exc
    try:
        _atomic_write_text(path, text)
    except OSError as exc:
        raise TaskError("state_write_failed", f"写入 JSON 失败 {path}：{exc}") from exc


def atomic_write_text(path: Path, text: str) -> None:
    try:
        _atomic_write_text(path, text)
    except OSError as exc:
        raise TaskError("state_write_failed", f"写入文件失败 {path}：{exc}") from exc


def read_json(path: Path) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class TaskStore:
    """JSON 任务状态文件存储。"""

    def __init__(self, tasks_dir: Path) -> None:
        self.tasks_dir = Path(tasks_dir)

    def path_for(self, task_id: str) -> Path:
        return self.tasks_dir / f"{task_id}.json"

    def exists(self, task_id: str) -> bool:
        return self.path_for(task_id).exists()

    def save(self, record: TaskRecord) -> Path:
        path = self.path_for(record.task_id)
        atomic_write_json(path, record.model_dump(mode="json"))
        return path

    def load(self, task_id: str) -> TaskRecord:
        path = self.path_for(task_id)
        if not path.exists():
            raise TaskError("task_not_found", f"任务不存在：{task_id}", details={"task_id": task_id})
        return self.load_path(path)

    def load_path(self, path: Path) -> TaskRecord:
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise TaskError(
                "state_write_failed",
                f"无法读取任务状态文件 {path}：{exc}",
                details={"path": str(path)},
            ) from exc
        if not isinstance(data, dict):
            raise TaskError("state_write_failed", f"任务状态文件格式非法：{path}")
        migrated = migrate_task_data(data)
        try:
            return TaskRecord.model_validate(migrated)
        except ValidationError as exc:
            raise TaskError(
                "task_schema_unsupported",
                f"任务状态文件字段校验失败 {path}：{exc}",
                details={"path": str(path)},
            ) from exc

    def list_tasks(self) -> list[TaskRecord]:
        if not self.tasks_dir.exists():
            return []
        records: list[TaskRecord] = []
        for path in sorted(self.tasks_dir.glob("*.json")):
            try:
                records.append(self.load_path(path))
            except TaskError:
                continue
        records.sort(key=lambda rec: rec.updated_at, reverse=True)
        return records

    def incomplete_tasks(self) -> list[TaskRecord]:
        return [rec for rec in self.list_tasks() if rec.is_active() or rec.status.value in ("interrupted", "cancelled")]
