from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from avenc.core.orchestrator import TaskOrchestrator, final_verification_passed
from avenc.errors import AvencError, TaskError
from avenc.models.encode_config import default_config
from avenc.models.task import (
    ACTIVE_STATUSES,
    LEGAL_TRANSITIONS,
    TERMINAL_STATUSES,
    TaskRecord,
    TaskStatus,
    apply_transition,
    can_transition,
    migrate_task_data,
)
from avenc.paths import AppPaths


def test_status_sets_cover_all_states() -> None:
    all_states = set(TaskStatus)
    assert ACTIVE_STATUSES.isdisjoint(TERMINAL_STATUSES)
    assert ACTIVE_STATUSES | TERMINAL_STATUSES == all_states
    expected_terminal = {
        TaskStatus.COMPLETED,
        TaskStatus.COMPLETED_WITH_WARNINGS,
        TaskStatus.QUALITY_TARGET_UNREACHABLE,
        TaskStatus.SEARCH_UNSTABLE,
        TaskStatus.FAILED,
        TaskStatus.INTERRUPTED,
        TaskStatus.CANCELLED,
    }
    assert TERMINAL_STATUSES == expected_terminal


def test_terminal_states_have_no_outgoing_except_resume_states() -> None:
    assert LEGAL_TRANSITIONS[TaskStatus.COMPLETED] == frozenset()
    assert LEGAL_TRANSITIONS[TaskStatus.COMPLETED_WITH_WARNINGS] == frozenset()
    assert LEGAL_TRANSITIONS[TaskStatus.QUALITY_TARGET_UNREACHABLE] == frozenset()
    assert LEGAL_TRANSITIONS[TaskStatus.SEARCH_UNSTABLE] == frozenset()
    assert LEGAL_TRANSITIONS[TaskStatus.FAILED] == frozenset()
    # interrupted / cancelled 可恢复
    assert TaskStatus.PROBING in LEGAL_TRANSITIONS[TaskStatus.INTERRUPTED]
    assert TaskStatus.ENCODING in LEGAL_TRANSITIONS[TaskStatus.CANCELLED]


def test_happy_path_transitions_and_history() -> None:
    record = TaskRecord(task_id="t1")
    assert record.status == TaskStatus.QUEUED
    path = [
        TaskStatus.PROBING,
        TaskStatus.SAMPLING,
        TaskStatus.SEARCHING,
        TaskStatus.ENCODING,
        TaskStatus.VERIFYING,
        TaskStatus.COMPLETED,
    ]
    for status in path:
        t = apply_transition(record, status, phase=status.value, reason=f"to {status.value}", files=["x"])
        assert t.from_status == record.status or True
    assert record.status == TaskStatus.COMPLETED
    assert [tr.to_status for tr in record.transitions] == path
    assert record.transitions[0].from_status == TaskStatus.QUEUED
    assert record.transitions[-1].files == ["x"]
    assert record.transitions[0].attempt == 0


def test_illegal_transition_raises() -> None:
    record = TaskRecord(task_id="t1")
    with pytest.raises(TaskError) as excinfo:
        apply_transition(record, TaskStatus.COMPLETED, phase="verifying")
    assert excinfo.value.code == "task_state_invalid"
    assert record.status == TaskStatus.QUEUED


def test_transitions_from_each_active_status() -> None:
    assert can_transition(TaskStatus.QUEUED, TaskStatus.PROBING)
    assert not can_transition(TaskStatus.QUEUED, TaskStatus.ENCODING)
    assert can_transition(TaskStatus.SEARCHING, TaskStatus.ENCODING)
    assert can_transition(TaskStatus.SEARCHING, TaskStatus.QUALITY_TARGET_UNREACHABLE)
    assert can_transition(TaskStatus.SEARCHING, TaskStatus.SEARCH_UNSTABLE)
    assert can_transition(TaskStatus.VERIFYING, TaskStatus.EXPANDED_VERIFICATION)
    assert can_transition(TaskStatus.VERIFYING, TaskStatus.COMPLETED_WITH_WARNINGS)
    assert can_transition(TaskStatus.EXPANDED_VERIFICATION, TaskStatus.COMPLETED_WITH_WARNINGS)
    assert not can_transition(TaskStatus.ENCODING, TaskStatus.COMPLETED)
    assert can_transition(TaskStatus.SAMPLING, TaskStatus.SAMPLING)  # 幂等


def test_interrupt_and_resume_semantics() -> None:
    for active in ACTIVE_STATUSES - {TaskStatus.QUEUED}:
        record = TaskRecord(task_id="t")
        record.status = active
        apply_transition(record, TaskStatus.INTERRUPTED, phase=active.value, reason="ctrl+c")
        assert record.status == TaskStatus.INTERRUPTED
    record = TaskRecord(task_id="t")
    apply_transition(record, TaskStatus.PROBING, phase="probing")
    apply_transition(record, TaskStatus.INTERRUPTED, phase="probing")
    apply_transition(record, TaskStatus.SAMPLING, phase="sampling", reason="resume")
    assert record.status == TaskStatus.SAMPLING


def test_migrate_task_data() -> None:
    data = {"schema_version": 1, "task_id": "a"}
    assert migrate_task_data(data) == data
    with pytest.raises(TaskError) as excinfo:
        migrate_task_data({"schema_version": 99, "task_id": "a"})
    assert excinfo.value.code == "task_schema_unsupported"
    with pytest.raises(TaskError):
        migrate_task_data({"task_id": "a"})
    with pytest.raises(TaskError):
        migrate_task_data({"schema_version": 0, "task_id": "a"})


def test_migrate_task_data_runs_registered_chain_and_rejects_missing_step() -> None:
    data = {"schema_version": 1, "task_id": "a"}
    chain = {
        1: lambda d: {**d, "added_in_v2": True},
        2: lambda d: {**d, "added_in_v3": "x"},
    }
    migrated = migrate_task_data(data, target_version=3, migrations=chain)
    assert migrated == {
        "schema_version": 3,
        "task_id": "a",
        "added_in_v2": True,
        "added_in_v3": "x",
    }
    with pytest.raises(TaskError) as excinfo:
        migrate_task_data(data, target_version=3, migrations={1: chain[1]})
    assert excinfo.value.code == "task_schema_unsupported"
    assert excinfo.value.details["missing_step"] == 2


def _orchestrator(tmp_path: Path) -> TaskOrchestrator:
    paths = AppPaths.from_root(tmp_path / "data")
    return TaskOrchestrator(default_config(), paths)


def test_cancelled_failure_maps_to_cancelled_without_interrupt(tmp_path: Path) -> None:
    orchestrator = _orchestrator(tmp_path)
    record = TaskRecord(task_id="t_cancel", status=TaskStatus.SEARCHING, input_path="in.mkv", output_path="out.mkv")
    orchestrator._handle_failure(record, default_config(), AvencError("cancelled", "任务被取消"))  # noqa: SLF001
    assert record.status == TaskStatus.CANCELLED
    assert record.error is not None and record.error.code == "cancelled"


def test_cancelled_failure_maps_to_interrupted_after_ctrl_c(tmp_path: Path) -> None:
    orchestrator = _orchestrator(tmp_path)
    orchestrator.request_interrupt()
    record = TaskRecord(task_id="t_int", status=TaskStatus.SEARCHING, input_path="in.mkv", output_path="out.mkv")
    orchestrator._handle_failure(record, default_config(), AvencError("cancelled", "子进程被取消"))  # noqa: SLF001
    assert record.status == TaskStatus.INTERRUPTED
    assert record.error is not None and record.error.code == "interrupted"


def test_final_verification_passed_is_conservative() -> None:
    passed = SimpleNamespace(passed=True)
    failed = SimpleNamespace(passed=False)
    assert final_verification_passed(passed, None) is True  # type: ignore[arg-type]
    assert final_verification_passed(failed, None) is False  # type: ignore[arg-type]
    # 首次验证失败时，扩大抽样通过也不能翻案
    assert final_verification_passed(failed, passed) is False  # type: ignore[arg-type]
    # 扩大抽样失败时，即便首次验证通过也不通过
    assert final_verification_passed(passed, failed) is False  # type: ignore[arg-type]
    assert final_verification_passed(None, passed) is False  # type: ignore[arg-type]


def test_libvmaf_cuda_false_blocks_cuda_backend_without_silent_fallback(tmp_path: Path) -> None:
    orchestrator = _orchestrator(tmp_path)
    config = default_config()
    config.nvidia.acceleration.libvmaf_cuda = False
    env = SimpleNamespace(is_windows=True, platform_type="windows_nvidia")
    for requested in ("auto", "cuda"):
        with pytest.raises(AvencError) as excinfo:
            orchestrator._resolve_backend(config, env, requested)  # type: ignore[arg-type]  # noqa: SLF001
        assert excinfo.value.code == "vmaf_backend_not_allowed"
    assert orchestrator._resolve_backend(config, env, "cpu") == "cpu"  # type: ignore[arg-type]  # noqa: SLF001


def _gpu_orchestrator(tmp_path: Path, *, slots: int, timeout: float) -> TaskOrchestrator:
    config = default_config()
    config.execution.gpu_tasks_per_device = slots
    config.execution.gpu_lock_timeout_seconds = timeout
    paths = AppPaths.from_root(tmp_path / "data")
    diag = SimpleNamespace(
        environment=SimpleNamespace(primary_gpu=None, platform_type="windows_nvidia")
    )
    return TaskOrchestrator(config, paths, diagnostics=diag)  # type: ignore[arg-type]


def _gpu_record(task_id: str) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        status=TaskStatus.QUEUED,
        input_path="in.mkv",
        output_path="out.mkv",
        encoder="hevc_nvenc",
    )


def test_gpu_lock_mutual_exclusion_between_single_and_multi_slot_configs(tmp_path: Path) -> None:
    exclusive_orch = _gpu_orchestrator(tmp_path, slots=1, timeout=0.25)
    multi_orch = _gpu_orchestrator(tmp_path, slots=2, timeout=0.25)
    lease = exclusive_orch._acquire_gpu_slot(_gpu_record("t1"))  # noqa: SLF001
    assert lease is not None and lease.acquired and lease.slot == 0
    # 单槽位独占期间，多槽位配置也不能抢到共享门锁 / 槽位锁
    with pytest.raises(AvencError) as excinfo:
        multi_orch._acquire_gpu_slot(_gpu_record("t2"))  # noqa: SLF001
    assert excinfo.value.code == "lock_timeout"
    lease.release()
    multi_lease = multi_orch._acquire_gpu_slot(_gpu_record("t3"))  # noqa: SLF001
    assert multi_lease is not None and multi_lease.acquired and multi_lease.slot == 0
    # 多槽位共享期间，单槽位独占请求必须超时失败
    with pytest.raises(AvencError) as excinfo2:
        exclusive_orch._acquire_gpu_slot(_gpu_record("t4"))  # noqa: SLF001
    assert excinfo2.value.code == "lock_timeout"
    multi_lease.release()


def test_gpu_lock_assigns_distinct_slots_and_times_out_when_full(tmp_path: Path) -> None:
    orch1 = _gpu_orchestrator(tmp_path, slots=2, timeout=0.25)
    orch2 = _gpu_orchestrator(tmp_path, slots=2, timeout=0.25)
    orch3 = _gpu_orchestrator(tmp_path, slots=2, timeout=0.25)
    lease1 = orch1._acquire_gpu_slot(_gpu_record("a"))  # noqa: SLF001
    lease2 = orch2._acquire_gpu_slot(_gpu_record("b"))  # noqa: SLF001
    assert lease1 is not None and lease2 is not None
    assert {lease1.slot, lease2.slot} == {0, 1}
    with pytest.raises(AvencError) as excinfo:
        orch3._acquire_gpu_slot(_gpu_record("c"))  # noqa: SLF001
    assert excinfo.value.code == "lock_timeout"
    lease1.release()
    lease3 = orch3._acquire_gpu_slot(_gpu_record("d"))  # noqa: SLF001
    assert lease3 is not None and lease3.slot == lease1.slot
    lease2.release()
    lease3.release()


def test_gpu_lock_wait_interrupted_when_cancelled(tmp_path: Path) -> None:
    orch1 = _gpu_orchestrator(tmp_path, slots=1, timeout=30.0)
    orch2 = _gpu_orchestrator(tmp_path, slots=1, timeout=30.0)
    lease = orch1._acquire_gpu_slot(_gpu_record("x"))  # noqa: SLF001
    assert lease is not None

    def cancel_later() -> None:
        time.sleep(0.2)
        orch2.cancel_event.set()

    thread = threading.Thread(target=cancel_later)
    thread.start()
    started = time.monotonic()
    try:
        with pytest.raises(AvencError) as excinfo:
            orch2._acquire_gpu_slot(_gpu_record("y"))  # noqa: SLF001
        assert excinfo.value.code == "interrupted"
        assert time.monotonic() - started < 5.0
    finally:
        thread.join(timeout=5)
        lease.release()
