from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from avenc.errors import TaskError
from avenc.models.task import TaskRecord, TaskStatus, apply_transition
from avenc.services.event_logger import EventLogError, EventLogger
from avenc.services.file_lock import FileLock, LockTimeoutError, is_lock_held, read_lock_metadata
from avenc.services.fingerprint import sha256_file
from avenc.services.json_store import TaskStore, atomic_write_json, read_json


def test_atomic_write_json_creates_and_replaces(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.json"
    atomic_write_json(target, {"a": 1, "中文": "值"})
    assert read_json(target) == {"a": 1, "中文": "值"}
    atomic_write_json(target, {"a": 2})
    assert read_json(target) == {"a": 2}
    # 不留下临时文件
    assert list(target.parent.iterdir()) == [target]


def test_atomic_write_failure_preserves_previous_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "state.json"
    atomic_write_json(target, {"valid": True})

    def broken_replace(src, dst):  # type: ignore[no-untyped-def]
        raise OSError("simulated crash during replace")

    monkeypatch.setattr("avenc.services.json_store.os.replace", broken_replace)
    with pytest.raises(TaskError):
        atomic_write_json(target, {"valid": False})
    monkeypatch.undo()
    assert read_json(target) == {"valid": True}
    # 临时文件被清理
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_task_store_roundtrip_and_list(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    record = TaskRecord(task_id="task_a", input_path="in.mkv", output_path="out.mkv", encoder="hevc_nvenc")
    apply_transition(record, TaskStatus.PROBING, phase="probing", reason="start")
    store.save(record)
    loaded = store.load("task_a")
    assert loaded.task_id == "task_a"
    assert loaded.status == TaskStatus.PROBING
    assert loaded.schema_version == 1
    assert len(loaded.transitions) == 1
    assert loaded.transitions[0].from_status == TaskStatus.QUEUED
    assert store.list_tasks()[0].task_id == "task_a"


def test_task_store_rejects_unknown_schema(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    path = store.path_for("future")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": 999, "task_id": "future"}), encoding="utf-8")
    with pytest.raises(TaskError) as excinfo:
        store.load("future")
    assert excinfo.value.code == "task_schema_unsupported"
    # 不静默重置文件
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == 999


def test_task_store_corrupt_file_raises(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    path = store.path_for("broken")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(TaskError):
        store.load("broken")


def test_task_not_found(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    with pytest.raises(TaskError) as excinfo:
        store.load("missing")
    assert excinfo.value.code == "task_not_found"


def test_event_logger_appends_jsonl(tmp_path: Path) -> None:
    logger = EventLogger(tmp_path / "events")
    logger.log("task_created", task_id="t1", input="a.mkv")
    logger.log("phase_started", task_id="t1", phase="probing")
    events = logger.read_events()
    assert [e["event"] for e in events] == ["task_created", "phase_started"]
    assert events[0]["task_id"] == "t1"
    files = list((tmp_path / "events").glob("*.jsonl"))
    assert len(files) == 1
    lines = files[0].read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert all(json.loads(line)["task_id"] == "t1" for line in lines)


def test_event_logger_thread_safety(tmp_path: Path) -> None:
    logger = EventLogger(tmp_path / "events")
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for seq in range(20):
                logger.log("tick", task_id=f"t{idx}", seq=seq)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    events = logger.read_events()
    assert len(events) == 80
    # 每行都是完整合法 JSON
    for path in (tmp_path / "events").glob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            json.loads(line)


def test_event_logger_failure_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    logger = EventLogger(blocker / "events")
    with pytest.raises(EventLogError):
        logger.log("task_created", task_id="t1")


def test_file_lock_exclusive_within_process(tmp_path: Path) -> None:
    path = tmp_path / "locks" / "task.lock"
    lock1 = FileLock(path, timeout=0.1, metadata={"task_id": "t1", "purpose": "task"})
    lock1.acquire()
    assert lock1.acquired
    assert is_lock_held(path)
    meta = read_lock_metadata(path)
    assert meta is not None and meta["task_id"] == "t1" and meta["pid"]
    lock2 = FileLock(path, timeout=0.2)
    with pytest.raises(LockTimeoutError) as excinfo:
        lock2.acquire()
    assert excinfo.value.code == "lock_timeout"
    assert not lock2.try_acquire()
    lock1.release()
    assert lock2.try_acquire()
    lock2.release()


def test_file_lock_metadata_refresh(tmp_path: Path) -> None:
    path = tmp_path / "lock"
    with FileLock(path, metadata={"stage": "encoding"}) as lock:
        lock.refresh(stage="verifying")
        meta = read_lock_metadata(path)
        assert meta is not None and meta["stage"] == "verifying"


def test_file_lock_cross_process_exclusion_and_crash_release(tmp_path: Path) -> None:
    path = tmp_path / "cross.lock"
    src_dir = str(Path(__file__).resolve().parents[2] / "src")
    lock_path = str(path)
    holder_code = (
        "import sys, time\n"
        f"sys.path.insert(0, {src_dir!r})\n"
        "from pathlib import Path\n"
        "from avenc.services.file_lock import FileLock\n"
        f"lock = FileLock(Path({lock_path!r}), metadata={{'holder': 'child'}})\n"
        "lock.acquire()\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder_code], stdout=subprocess.PIPE, text=True)
    try:
        line = proc.stdout.readline().strip() if proc.stdout else ""
        assert line == "LOCKED"
        lock = FileLock(path, timeout=0.2)
        with pytest.raises(LockTimeoutError):
            lock.acquire()
        assert read_lock_metadata(path)["holder"] == "child"
    finally:
        proc.kill()
        proc.wait(timeout=10)
    # 子进程被杀后操作系统释放锁，父进程可以立即获取
    lock = FileLock(path, timeout=2.0)
    lock.acquire()
    assert lock.acquired
    lock.release()


def test_sha256_streaming_matches_hashlib(tmp_path: Path) -> None:
    import hashlib

    data = bytes(range(256)) * 5000
    target = tmp_path / "blob.bin"
    target.write_bytes(data)
    chunks: list[int] = []
    digest = sha256_file(target, chunk_size=4096, progress=chunks.append)
    assert digest == hashlib.sha256(data).hexdigest()
    assert chunks[-1] == len(data)
    assert len(chunks) > 10
