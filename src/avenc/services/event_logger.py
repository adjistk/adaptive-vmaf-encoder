"""JSONL 事件追加日志（多任务写入通过文件锁串行化）。"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from avenc.errors import AvencError
from avenc.services.file_lock import FileLock


class EventLogError(AvencError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__("event_log_failed", message, details=details)


class EventLogger:
    """追加式 JSONL 事件日志。

    每次写入都获取该日期文件对应的排他锁，然后以追加模式写入单行 JSON 并 fsync。
    写入失败会抛出 ``EventLogError``，由调用方记录并处理，绝不静默丢弃。
    """

    def __init__(self, events_dir: Path) -> None:
        self.events_dir = Path(events_dir)

    def _date_str(self, timestamp: datetime | None = None) -> str:
        now = timestamp or datetime.now(UTC)
        return now.astimezone().strftime("%Y-%m-%d")

    def log(self, event: str, *, task_id: str | None = None, **fields: Any) -> dict[str, Any]:
        now = datetime.now(UTC)
        record: dict[str, Any] = {
            "timestamp": now.isoformat(timespec="milliseconds"),
            "event": event,
            "task_id": task_id,
        }
        record.update(fields)
        date_str = self._date_str(now)
        target = self.events_dir / f"{date_str}.jsonl"
        lock_path = self.events_dir / f".{date_str}.lock"
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        try:
            self.events_dir.mkdir(parents=True, exist_ok=True)
            lock = FileLock(lock_path, timeout=10.0, metadata={"purpose": "events", "file": str(target)})
            lock.acquire()
            try:
                with open(target, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                lock.release()
        except AvencError as exc:
            raise EventLogError(f"事件日志写入失败：{exc.message}", details={"event": event, "task_id": task_id}) from exc
        except OSError as exc:
            raise EventLogError(
                f"事件日志写入失败（{target}）：{exc}", details={"event": event, "task_id": task_id}
            ) from exc
        return record

    def read_events(self, date_str: str | None = None) -> list[dict[str, Any]]:
        if date_str is not None:
            files = [self.events_dir / f"{date_str}.jsonl"]
        else:
            files = sorted(self.events_dir.glob("*.jsonl"))
        events: list[dict[str, Any]] = []
        for path in files:
            if not path.exists():
                continue
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        events.append(obj)
        return events
