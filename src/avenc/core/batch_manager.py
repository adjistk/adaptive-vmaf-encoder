"""批量目录处理：确定性扫描、并发 worker、GPU 设备锁、失败隔离、中断与汇总。"""

from __future__ import annotations

import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from avenc.core.orchestrator import EncodeOptions, TaskOrchestrator, exit_code_for_task
from avenc.core.reports import build_summary_row, write_summary_json
from avenc.core.scanner import scan_inputs
from avenc.errors import AvencError, InputError
from avenc.models.report import SummaryRow
from avenc.models.task import ErrorDetail, TaskRecord, TaskStatus, apply_transition


@dataclass
class BatchResult:
    records: list[TaskRecord] = field(default_factory=list)
    exit_code: int = 0
    summary: dict[str, Any] = field(default_factory=dict)
    batch_report_path: str | None = None


def aggregate_exit_code(records: list[TaskRecord]) -> int:
    failed = [rec for rec in records if rec.status == TaskStatus.FAILED]
    if failed:
        codes = [exit_code_for_task(rec) for rec in failed]
        nonzero = [code for code in codes if code != 0]
        return nonzero[0] if nonzero else 1
    for status, code in (
        (TaskStatus.QUALITY_TARGET_UNREACHABLE, 6),
        (TaskStatus.SEARCH_UNSTABLE, 7),
        (TaskStatus.INTERRUPTED, 8),
        (TaskStatus.CANCELLED, 1),
    ):
        if any(rec.status == status for rec in records):
            return code
    return 0


def summarize_records(records: list[TaskRecord], elapsed_seconds: float) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for rec in records:
        counts[rec.status.value] = counts.get(rec.status.value, 0) + 1
    rows: list[SummaryRow] = [build_summary_row(rec) for rec in records]
    return {
        "total": len(records),
        "counts": counts,
        "completed": counts.get(TaskStatus.COMPLETED.value, 0),
        "completed_with_warnings": counts.get(TaskStatus.COMPLETED_WITH_WARNINGS.value, 0),
        "failed": counts.get(TaskStatus.FAILED.value, 0),
        "quality_target_unreachable": counts.get(TaskStatus.QUALITY_TARGET_UNREACHABLE.value, 0),
        "search_unstable": counts.get(TaskStatus.SEARCH_UNSTABLE.value, 0),
        "interrupted": counts.get(TaskStatus.INTERRUPTED.value, 0),
        "cancelled": counts.get(TaskStatus.CANCELLED.value, 0),
        "elapsed_seconds": round(elapsed_seconds, 3),
        "rows": [row.model_dump(mode="json") for row in rows],
        "exit_code": aggregate_exit_code(records),
    }


class BatchManager:
    def __init__(self, orchestrator: TaskOrchestrator, *, workers: int = 1) -> None:
        self.orchestrator = orchestrator
        self.workers = max(1, workers)
        self.cancel_event = orchestrator.cancel_event

    def _mark_remaining_interrupted(self, inputs: list[Path], options: EncodeOptions) -> list[TaskRecord]:
        records: list[TaskRecord] = []
        for input_path in inputs:
            try:
                record = self.orchestrator.build_task_record(input_path, options)
                apply_transition(
                    record,
                    TaskStatus.INTERRUPTED,
                    phase="queued",
                    reason="batch_interrupted_before_start",
                )
                record.error = ErrorDetail(
                    code="interrupted",
                    message="批处理被中断，任务尚未开始执行",
                    hint="使用 avenc resume 恢复该任务。",
                )
                self.orchestrator._save(record)  # noqa: SLF001
                self.orchestrator._finalize_report(record, self.orchestrator.config)  # noqa: SLF001
                records.append(record)
            except AvencError:
                continue
        return records

    def _failed_record(self, input_path: Path, options: EncodeOptions, exc: AvencError) -> TaskRecord:
        task_id = f"t_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
        record = TaskRecord(
            task_id=task_id,
            status=TaskStatus.QUEUED,
            input_path=str(input_path.resolve()),
            output_path="",
            encoder=options.encoder or "",
            config_snapshot=self.orchestrator.config.model_dump(mode="json"),
            config_hash=self.orchestrator.config.config_hash(),
            options={
                "encoder": options.encoder,
                "vmaf_backend": options.vmaf_backend,
                "overwrite": options.overwrite,
                "allow_best_effort": options.allow_best_effort,
            },
        )
        try:
            apply_transition(record, TaskStatus.FAILED, phase="preflight", reason=exc.code)
        except AvencError:
            record.status = TaskStatus.FAILED
            record.phase = "preflight"
        record.error = ErrorDetail(code=exc.code, message=exc.message, hint=exc.hint)
        self.orchestrator._save(record)  # noqa: SLF001
        self.orchestrator._emit(record, "task_failed", status="failed", error_code=exc.code)  # noqa: SLF001
        self.orchestrator._finalize_report(record, self.orchestrator.config)  # noqa: SLF001
        return record

    def scan(
        self,
        directory: Path,
        *,
        recursive: bool = True,
        exclude_dirs: list[Path] | None = None,
    ) -> list[Path]:
        excluded = [self.orchestrator.paths.data_dir]
        if exclude_dirs:
            excluded.extend(Path(p) for p in exclude_dirs if p is not None)
        return scan_inputs(
            directory,
            recursive=recursive,
            exclude_dirs=excluded,
        )

    def run_directory(
        self,
        directory: Path,
        options: EncodeOptions | None = None,
        *,
        recursive: bool = True,
    ) -> BatchResult:
        options = options or EncodeOptions()
        started = time.monotonic()
        # 先完成一次能力检测（含 smoke test），避免每个任务重复检测
        self.orchestrator.diagnostics()
        exclude = [options.output_dir] if options.output_dir is not None else None
        inputs = self.scan(directory, recursive=recursive, exclude_dirs=exclude)
        if not inputs:
            raise InputError(
                "input_invalid",
                f"目录中未找到可处理的媒体文件：{directory}",
                details={"directory": str(directory), "recursive": recursive},
            )
        records: list[TaskRecord] = []
        if self.workers == 1:
            processed = 0
            try:
                for idx, input_path in enumerate(inputs):
                    if self.cancel_event.is_set():
                        records.extend(self._mark_remaining_interrupted(inputs[idx:], options))
                        processed = len(inputs)
                        break
                    try:
                        records.append(self.orchestrator.encode_file(input_path, options))
                    except AvencError as exc:
                        records.append(self._failed_record(input_path, options, exc))
                    processed = idx + 1
                    if records and records[-1].status == TaskStatus.INTERRUPTED:
                        records.extend(self._mark_remaining_interrupted(inputs[idx + 1 :], options))
                        processed = len(inputs)
                        break
            except KeyboardInterrupt:
                self.orchestrator.request_interrupt()
                self.orchestrator.runner.terminate_active()
                records.extend(self._mark_remaining_interrupted(inputs[processed:], options))
        else:
            records = self._run_parallel(inputs, options)
        elapsed = time.monotonic() - started
        summary = summarize_records(records, elapsed)
        batch_dir = self.orchestrator.paths.reports_dir / "batches"
        batch_dir.mkdir(parents=True, exist_ok=True)
        batch_path = batch_dir / f"batch_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.json"
        rows = [build_summary_row(rec) for rec in records]
        write_summary_json(batch_path, rows)
        summary["batch_report_path"] = str(batch_path)
        return BatchResult(
            records=records,
            exit_code=int(summary["exit_code"]),
            summary=summary,
            batch_report_path=str(batch_path),
        )

    def _run_parallel(self, inputs: list[Path], options: EncodeOptions) -> list[TaskRecord]:
        results: dict[str, TaskRecord] = {}
        order: dict[str, int] = {str(path): idx for idx, path in enumerate(inputs)}
        pending: dict[Future[TaskRecord], Path] = {}

        def worker(input_path: Path) -> TaskRecord:
            if self.cancel_event.is_set():
                records = self._mark_remaining_interrupted([input_path], options)
                if records:
                    return records[0]
                return self._failed_record(
                    input_path, options, AvencError("interrupted", "批处理已取消")
                )
            try:
                return self.orchestrator.encode_file(input_path, options)
            except AvencError as exc:
                return self._failed_record(input_path, options, exc)

        executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="avenc-batch")
        try:
            for input_path in inputs:
                pending[executor.submit(worker, input_path)] = input_path
            for future in as_completed(pending):
                input_path = pending[future]
                try:
                    record = future.result()
                except Exception as exc:  # noqa: BLE001
                    recs = self._mark_remaining_interrupted([input_path], options)
                    record = recs[0] if recs else self._failed_record(
                        input_path, options, AvencError("process_failed", f"worker 异常：{exc}")
                    )
                results[str(input_path)] = record
        except KeyboardInterrupt:
            self.orchestrator.request_interrupt()
            self.orchestrator.runner.terminate_active()
            for future, input_path in pending.items():
                if future.cancel():
                    recs = self._mark_remaining_interrupted([input_path], options)
                    if recs:
                        results[str(input_path)] = recs[0]
                    continue
                try:
                    record = future.result(timeout=60)
                except Exception:  # noqa: BLE001
                    recs = self._mark_remaining_interrupted([input_path], options)
                    if recs:
                        results[str(input_path)] = recs[0]
                    continue
                results[str(input_path)] = record
        finally:
            executor.shutdown(wait=True, cancel_futures=False)
        ordered = sorted(results.values(), key=lambda rec: order.get(rec.input_path, 1 << 30))
        return ordered
