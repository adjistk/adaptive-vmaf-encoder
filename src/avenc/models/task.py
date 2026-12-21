"""任务状态机与任务记录模型。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from avenc import TASK_SCHEMA_VERSION
from avenc.errors import TaskError


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class TaskStatus(StrEnum):
    QUEUED = "queued"
    PROBING = "probing"
    SAMPLING = "sampling"
    SEARCHING = "searching"
    ENCODING = "encoding"
    VERIFYING = "verifying"
    EXPANDED_VERIFICATION = "expanded_verification"
    COMPLETED = "completed"
    COMPLETED_WITH_WARNINGS = "completed_with_warnings"
    QUALITY_TARGET_UNREACHABLE = "quality_target_unreachable"
    SEARCH_UNSTABLE = "search_unstable"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


ACTIVE_STATUSES: frozenset[TaskStatus] = frozenset(
    {
        TaskStatus.QUEUED,
        TaskStatus.PROBING,
        TaskStatus.SAMPLING,
        TaskStatus.SEARCHING,
        TaskStatus.ENCODING,
        TaskStatus.VERIFYING,
        TaskStatus.EXPANDED_VERIFICATION,
    }
)

TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(set(TaskStatus) - ACTIVE_STATUSES)

# 允许的状态转换；恢复时允许从 interrupted / cancelled 回到任意进行中阶段。
LEGAL_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.QUEUED: frozenset(
        {
            TaskStatus.PROBING,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.PROBING: frozenset(
        {TaskStatus.SAMPLING, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED}
    ),
    TaskStatus.SAMPLING: frozenset(
        {TaskStatus.SEARCHING, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED}
    ),
    TaskStatus.SEARCHING: frozenset(
        {
            TaskStatus.ENCODING,
            TaskStatus.QUALITY_TARGET_UNREACHABLE,
            TaskStatus.SEARCH_UNSTABLE,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.ENCODING: frozenset(
        {TaskStatus.VERIFYING, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED}
    ),
    TaskStatus.VERIFYING: frozenset(
        {
            TaskStatus.EXPANDED_VERIFICATION,
            TaskStatus.COMPLETED,
            TaskStatus.COMPLETED_WITH_WARNINGS,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.EXPANDED_VERIFICATION: frozenset(
        {
            TaskStatus.COMPLETED,
            TaskStatus.COMPLETED_WITH_WARNINGS,
            TaskStatus.FAILED,
            TaskStatus.INTERRUPTED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.INTERRUPTED: frozenset(
        {
            TaskStatus.PROBING,
            TaskStatus.SAMPLING,
            TaskStatus.SEARCHING,
            TaskStatus.ENCODING,
            TaskStatus.VERIFYING,
            TaskStatus.EXPANDED_VERIFICATION,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.CANCELLED: frozenset(
        {
            TaskStatus.PROBING,
            TaskStatus.SAMPLING,
            TaskStatus.SEARCHING,
            TaskStatus.ENCODING,
            TaskStatus.VERIFYING,
            TaskStatus.EXPANDED_VERIFICATION,
        }
    ),  # noqa: E501
    TaskStatus.FAILED: frozenset(),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.COMPLETED_WITH_WARNINGS: frozenset(),
    TaskStatus.QUALITY_TARGET_UNREACHABLE: frozenset(),
    TaskStatus.SEARCH_UNSTABLE: frozenset(),
}


def can_transition(current: TaskStatus, target: TaskStatus) -> bool:
    if current == target:
        return True
    return target in LEGAL_TRANSITIONS.get(current, frozenset())


class StateTransition(BaseModel):
    from_status: TaskStatus
    to_status: TaskStatus
    timestamp: str
    phase: str
    attempt: int = 0
    reason: str = ""
    files: list[str] = Field(default_factory=list)


class ProcessHandle(BaseModel):
    pid: int | None = None
    command: list[str] = Field(default_factory=list)
    started_at: str = ""
    stage: str = ""
    log_path: str = ""


class ErrorDetail(BaseModel):
    code: str
    message: str
    hint: str = ""


class TaskRecord(BaseModel):
    schema_version: int = TASK_SCHEMA_VERSION
    task_id: str
    status: TaskStatus = TaskStatus.QUEUED
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    phase: str = "queued"
    input_path: str = ""
    output_path: str = ""
    encoder: str = ""
    encoder_quality_param: str = ""
    pix_fmt: str = ""
    vmaf_backend: str | None = None
    config_snapshot: dict[str, Any] = Field(default_factory=dict)
    config_hash: str = ""
    options: dict[str, Any] = Field(default_factory=dict)
    input_fingerprint: str | None = None
    input_info: dict[str, Any] | None = None
    completed_phases: list[str] = Field(default_factory=list)
    attempts: int = 0
    transitions: list[StateTransition] = Field(default_factory=list)
    sample_plan: dict[str, Any] | None = None
    search_result: dict[str, Any] | None = None
    selected_quality: float | None = None
    full_encode_command: list[str] | None = None
    ffmpeg_version: str = ""
    gpu_info: dict[str, Any] | None = None
    temp_output: str | None = None
    output_verified: bool = False
    output_validation: dict[str, Any] | None = None
    verification_plan: dict[str, Any] | None = None
    verification_result: dict[str, Any] | None = None
    expanded_plan: dict[str, Any] | None = None
    expanded_result: dict[str, Any] | None = None
    anomalies: list[dict[str, Any]] = Field(default_factory=list)
    anomaly_report_path: str | None = None
    report_path: str | None = None
    error: ErrorDetail | None = None
    warnings: list[str] = Field(default_factory=list)
    process: ProcessHandle | None = None
    elapsed_seconds: float = 0.0
    stats: dict[str, Any] = Field(default_factory=dict)

    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES


def apply_transition(
    record: TaskRecord,
    target: TaskStatus,
    *,
    phase: str,
    reason: str = "",
    files: list[str] | None = None,
    force: bool = False,
) -> StateTransition:
    """校验并应用任务状态转换，记录转换历史。"""
    current = record.status
    if not can_transition(current, target) and not force:
        raise TaskError(
            "task_state_invalid",
            f"非法任务状态转换：{current.value} -> {target.value}",
            details={"task_id": record.task_id, "from": current.value, "to": target.value},
        )
    transition = StateTransition(
        from_status=current,
        to_status=target,
        timestamp=utc_now(),
        phase=phase,
        attempt=record.attempts,
        reason=reason,
        files=files or [],
    )
    record.status = target
    record.phase = phase
    record.updated_at = transition.timestamp
    record.transitions.append(transition)
    return transition


TaskMigration = Callable[[dict[str, Any]], dict[str, Any]]

# 逐版本迁移注册表：key 为源 schema_version，迁移函数返回升级到 key+1 的数据。
# 当前 schema 为 1，没有历史版本；未来提升 TASK_SCHEMA_VERSION 时必须在此登记每一步迁移，
# 缺失步骤会在 migrate_task_data 中明确报错而不是伪造版本号。
TASK_MIGRATIONS: dict[int, TaskMigration] = {}


def migrate_task_data(
    data: dict[str, Any],
    *,
    target_version: int | None = None,
    migrations: dict[int, TaskMigration] | None = None,
) -> dict[str, Any]:
    """按 schema_version 逐版本迁移旧任务数据。

    旧版本必须通过注册的迁移链升级到目标版本；缺少迁移步骤或不支持的版本必须明确报错，
    不能静默重置或只改写 schema_version。
    """
    target = TASK_SCHEMA_VERSION if target_version is None else target_version
    registry = TASK_MIGRATIONS if migrations is None else migrations
    version = data.get("schema_version")
    if version == target:
        return data
    if not isinstance(version, int) or version < 1 or version > target:
        raise TaskError(
            "task_schema_unsupported",
            f"不支持的任务状态 schema_version={version!r}（当前支持 {target}）",
            details={"schema_version": version, "supported": target},
        )
    migrated = dict(data)
    current = version
    while current < target:
        migration = registry.get(current)
        if migration is None:
            raise TaskError(
                "task_schema_unsupported",
                f"缺少任务状态迁移步骤 schema_version {current} -> {current + 1}",
                details={"schema_version": version, "target": target, "missing_step": current},
            )
        migrated = dict(migration(migrated))
        current += 1
        migrated["schema_version"] = current
    return migrated
