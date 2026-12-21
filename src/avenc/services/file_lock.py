"""基于 portalocker 的跨平台文件锁（任务锁、IO 锁、GPU 设备锁）。

设计说明：
- 锁本身由操作系统文件锁实现（进程崩溃时由内核自动释放）。
- 持有者元数据写入独立的 ``<lock>.meta.json`` 文件（Windows 的字节范围锁会阻止读取被锁定
  文件的内容，因此元数据不能放在锁文件本体中）。
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import portalocker

from avenc.errors import AvencError, TaskError


class LockTimeoutError(AvencError):
    def __init__(self, path: Path, metadata: dict[str, Any] | None = None) -> None:
        super().__init__(
            "lock_timeout",
            f"获取文件锁超时：{path}",
            details={"lock_path": str(path), "holder": metadata or {}},
        )


class TaskAlreadyRunningError(TaskError):
    def __init__(self, task_id: str, metadata: dict[str, Any] | None = None) -> None:
        super().__init__(
            "task_already_running",
            f"任务 {task_id} 正在被其他进程执行",
            details={"task_id": task_id, "holder": metadata or {}},
        )


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def metadata_path_for(lock_path: Path) -> Path:
    return lock_path.with_name(lock_path.name + ".meta.json")


def _write_metadata_file(lock_path: Path, metadata: dict[str, Any]) -> None:
    meta_path = metadata_path_for(lock_path)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, meta_path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


class FileLock:
    """文件锁（默认独占，可选共享）。

    - 使用操作系统文件锁（进程崩溃时由内核自动释放）。
    - 锁元数据写入独立 meta 文件（pid、hostname、task_id、获取时间、用途）。
    - 支持超时与元数据刷新。
    - ``shared=True`` 时获取共享锁：多个共享持有者可并行，但会阻塞独占请求。
    """

    def __init__(
        self,
        path: Path,
        *,
        timeout: float = 0.0,
        poll_interval: float = 0.05,
        metadata: dict[str, Any] | None = None,
        shared: bool = False,
    ) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.shared = shared
        base_meta: dict[str, Any] = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "acquired_at": _now_iso(),
            "lock_file": str(self.path),
        }
        if metadata:
            base_meta.update(metadata)
        self.metadata = base_meta
        self._fh: Any = None
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def _try_lock_once(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+", encoding="utf-8")
        try:
            mode = portalocker.LOCK_SH if self.shared else portalocker.LOCK_EX
            portalocker.lock(fh, mode | portalocker.LOCK_NB)
        except portalocker.exceptions.LockException:
            fh.close()
            return False
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def _write_metadata(self) -> None:
        meta = dict(self.metadata)
        meta["updated_at"] = _now_iso()
        _write_metadata_file(self.path, meta)

    def acquire(self, timeout: float | None = None) -> None:
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            if self._try_lock_once():
                self._acquired = True
                self._write_metadata()
                return
            if time.monotonic() >= deadline:
                raise LockTimeoutError(self.path, read_lock_metadata(self.path))
            time.sleep(self.poll_interval)

    def try_acquire(self) -> bool:
        if self._try_lock_once():
            self._acquired = True
            self._write_metadata()
            return True
        return False

    def refresh(self, **updates: Any) -> None:
        self.metadata.update(updates)
        self._write_metadata()

    def release(self) -> None:
        if self._fh is not None:
            try:
                portalocker.unlock(self._fh)
            except Exception:
                pass
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None
        if self._acquired:
            try:
                metadata_path_for(self.path).unlink(missing_ok=True)
            except OSError:
                pass
        self._acquired = False

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def read_lock_metadata(path: Path) -> dict[str, Any] | None:
    meta_path = metadata_path_for(path)
    try:
        with open(meta_path, encoding="utf-8") as fh:
            raw = fh.read().strip()
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def is_lock_held(path: Path) -> bool:
    """探测锁文件当前是否被其他进程持有（不破坏已有锁）。"""
    if not path.exists():
        return False
    lock = FileLock(path)
    if lock.try_acquire():
        lock.release()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def gpu_lock_path(locks_dir: Path, device_index: int = 0) -> Path:
    return locks_dir / f"gpu_{device_index}.lock"


def io_lock_path(locks_dir: Path, input_path: Path, output_path: Path) -> Path:
    import hashlib

    key = hashlib.sha256(
        f"{os.path.normcase(str(input_path))}|{os.path.normcase(str(output_path))}".encode()
    ).hexdigest()[:24]
    return locks_dir / f"io_{key}.lock"


def task_lock_path(locks_dir: Path, task_id: str) -> Path:
    return locks_dir / f"task_{task_id}.lock"
