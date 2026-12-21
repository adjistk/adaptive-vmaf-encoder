"""任务报告：单任务 JSON、异常 JSON/CSV、汇总 CSV/JSON 与 upsert。"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from avenc import REPORT_SCHEMA_VERSION
from avenc.models.report import AnomalyRow, SummaryRow, TaskReport
from avenc.models.task import TaskRecord, TaskStatus
from avenc.paths import AppPaths
from avenc.services.json_store import atomic_write_json, atomic_write_text

NOTE_LIST = [
    "Sample bytes are an estimated proxy for final output size, not a strict guarantee.",
    "Best parameter means the best among tested candidates under the fixed sample set, "
    "encoder build and attempt budget; it is not a global optimum.",
    "Anomaly positions come from sampling and do not identify every distorted frame.",
    "P1 VMAF is recorded for information only and is not a pass/fail gate in this version.",
]

SUMMARY_CSV_FIELDS = list(SummaryRow.model_fields.keys())
ANOMALY_CSV_FIELDS = list(AnomalyRow.model_fields.keys())


def _aggregate_of(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not result:
        return None
    agg = result.get("aggregate")
    return agg if isinstance(agg, dict) else None


def _search_stats(record: TaskRecord) -> dict[str, Any] | None:
    if not record.search_result:
        return None
    if record.search_result.get("selected"):
        return record.search_result["selected"]
    best = record.search_result.get("best_quality")
    return best if isinstance(best, dict) else None


def _coverage_text(plan_info: dict[str, Any] | None, total_duration: float) -> str:
    if not plan_info:
        return ""
    plan = plan_info.get("plan", {}) if isinstance(plan_info, dict) else {}
    segments = plan.get("segments", []) if isinstance(plan, dict) else []
    sampled_duration = sum(float(s.get("duration", 0.0)) for s in segments if isinstance(s, dict))
    coverage = f"{len(segments)} segments, {sampled_duration:.1f}s sampled"
    if total_duration > 0:
        coverage += f" ({sampled_duration / total_duration * 100.0:.2f}% of {total_duration:.1f}s)"
    return coverage


def _satisfied(record: TaskRecord) -> bool | None:
    """与编排器一致的保守口径：独立验证不通过即不满足；扩大抽样不能把失败改判为通过。"""
    if record.status not in (
        TaskStatus.COMPLETED,
        TaskStatus.COMPLETED_WITH_WARNINGS,
    ):
        return None
    if record.stats.get("degraded_best_effort"):
        return False
    if not record.verification_result:
        return None
    if not record.verification_result.get("passed"):
        return False
    if record.expanded_result:
        return bool(record.expanded_result.get("passed"))
    return True


def build_summary_row(record: TaskRecord) -> SummaryRow:
    search = _search_stats(record)
    search_agg = search.get("vmaf", {}) if search else {}
    verification = record.verification_result or {}
    ver_agg = _aggregate_of(verification) or {}
    expanded = record.expanded_result or {}
    exp_agg = _aggregate_of(expanded) or {}
    output_size: int | None = None
    if record.output_path:
        p = Path(record.output_path)
        if p.exists():
            try:
                output_size = p.stat().st_size
            except OSError:
                output_size = None
    target = None
    p5_min = None
    if record.search_result:
        target = record.search_result.get("target_vmaf")
        p5_min = record.search_result.get("p5_minimum")
    total_duration = 0.0
    if record.input_info:
        total_duration = float(record.input_info.get("duration", 0.0) or 0.0)
    return SummaryRow(
        task_id=record.task_id,
        timestamp=record.updated_at,
        input_path=record.input_path,
        output_path=record.output_path,
        status=record.status.value,
        encoder=record.encoder,
        quality_parameter=record.encoder_quality_param,
        quality_value=record.selected_quality,
        vmaf_backend=record.vmaf_backend or "",
        target_vmaf=target,
        p5_minimum=p5_min,
        search_mean_vmaf=search_agg.get("mean_vmaf"),
        search_p5_vmaf=search_agg.get("p5_vmaf"),
        search_sample_bytes=search.get("sample_bytes") if search else None,
        verification_mean_vmaf=ver_agg.get("mean_vmaf"),
        verification_p5_vmaf=ver_agg.get("p5_vmaf"),
        verification_p1_vmaf=ver_agg.get("p1_vmaf"),
        expanded_mean_vmaf=exp_agg.get("mean_vmaf"),
        expanded_p5_vmaf=exp_agg.get("p5_vmaf"),
        expanded_p1_vmaf=exp_agg.get("p1_vmaf"),
        verification_sampling_coverage=_coverage_text(record.verification_plan, total_duration),
        expanded_sampling_coverage=_coverage_text(record.expanded_plan, total_duration),
        output_size_bytes=output_size,
        anomaly_count=len(record.anomalies),
        quality_satisfied=_satisfied(record),
        quality_warning=record.status == TaskStatus.COMPLETED_WITH_WARNINGS or bool(
            record.stats.get("verification_skipped", False)
        ),
        degraded_best_effort=bool(record.stats.get("degraded_best_effort", False)),
        search_status=(record.search_result or {}).get("status", ""),
        verification_passed=verification.get("passed") if verification else None,
        error_code=record.error.code if record.error else "",
        error_message=record.error.message if record.error else "",
        elapsed_seconds=record.elapsed_seconds,
    )


def build_anomaly_rows(record: TaskRecord) -> list[AnomalyRow]:
    summary = build_summary_row(record)
    total_duration = 0.0
    if record.input_info:
        total_duration = float(record.input_info.get("duration", 0.0) or 0.0)
    plan_by_stage: dict[str, dict[str, Any]] = {}
    if record.verification_plan:
        plan_by_stage["verification"] = record.verification_plan
    if record.expanded_plan:
        plan_by_stage["expanded_verification"] = record.expanded_plan
    rows: list[AnomalyRow] = []
    for item in record.anomalies:
        stage = str(item.get("stage", ""))
        plan_info = plan_by_stage.get(stage, {})
        plan = plan_info.get("plan", {}) if isinstance(plan_info, dict) else {}
        segments = plan.get("segments", []) if isinstance(plan, dict) else []
        sampled_duration = sum(float(s.get("duration", 0.0)) for s in segments if isinstance(s, dict))
        coverage = f"{len(segments)} segments, {sampled_duration:.1f}s sampled"
        if total_duration > 0:
            coverage += f" ({sampled_duration / total_duration * 100.0:.2f}% of {total_duration:.1f}s)"
        rows.append(
            AnomalyRow(
                task_id=record.task_id,
                input_path=record.input_path,
                output_path=record.output_path,
                encoder=record.encoder,
                quality_parameter=record.encoder_quality_param,
                quality_value=summary.quality_value,
                target_vmaf=summary.target_vmaf,
                p5_minimum=summary.p5_minimum,
                verification_mean_vmaf=summary.verification_mean_vmaf,
                verification_p5_vmaf=summary.verification_p5_vmaf,
                verification_p1_vmaf=summary.verification_p1_vmaf,
                expanded_mean_vmaf=summary.expanded_mean_vmaf,
                expanded_p5_vmaf=summary.expanded_p5_vmaf,
                expanded_p1_vmaf=summary.expanded_p1_vmaf,
                stage=stage,
                segment_index=item.get("segment_index"),
                start_seconds=item.get("start"),
                duration_seconds=item.get("duration"),
                segment_mean_vmaf=item.get("mean_vmaf"),
                segment_p5_vmaf=item.get("p5_vmaf"),
                reason=str(item.get("reason", "")),
                sampling_coverage=coverage,
            )
        )
    return rows


def build_task_report(record: TaskRecord) -> TaskReport:
    notes = list(NOTE_LIST)
    if record.stats.get("degraded_best_effort"):
        notes.append(
            "DEGRADED MODE: quality constraints were not satisfiable within encoder bounds; "
            "best-effort candidate was used with explicit authorization (satisfiable=false)."
        )
    notes.extend(record.warnings)
    return TaskReport(
        generated_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
        task=record.model_dump(mode="json"),
        summary=build_summary_row(record),
        search=record.search_result,
        verification=record.verification_result,
        expanded_verification=record.expanded_result,
        anomalies=list(record.anomalies),
        notes=notes,
    )


def _csv_text(fieldnames: list[str], rows: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: ("" if row.get(key) is None else row.get(key)) for key in fieldnames})
    return buffer.getvalue()


def _upsert_csv(
    path: Path,
    fields: list[str],
    rows: list[dict[str, Any]],
    *,
    key_field: str,
    replace_key_value: str,
    unique_key: bool = True,
) -> None:
    existing: list[dict[str, str]] = []
    if path.exists():
        try:
            with open(path, encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh)
                if reader.fieldnames == fields:
                    existing = [dict(row) for row in reader]
        except (OSError, csv.Error):
            existing = []
    kept = [row for row in existing if row.get(key_field) != replace_key_value]
    kept.extend({key: ("" if row.get(key) is None else str(row.get(key, ""))) for key in fields} for row in rows)
    if unique_key and key_field == "task_id":
        # 汇总表每个任务只保留最新一行；异常表同一任务允许保留多条异常区间
        by_id: dict[str, dict[str, str]] = {}
        for row in kept:
            by_id[row.get("task_id", "")] = row
        kept = list(by_id.values())
    atomic_write_text(path, _csv_text(fields, kept))


def write_task_reports(paths: AppPaths, record: TaskRecord, config_report_formats: list[str] | None = None) -> dict[str, str]:
    """写出单任务报告，并 upsert 汇总/异常 CSV。返回关键文件路径。"""
    paths.ensure()
    formats = config_report_formats or ["csv", "json"]
    result: dict[str, str] = {}
    if "json" in formats:
        report = build_task_report(record)
        task_report_path = paths.task_report_path(record.task_id)
        atomic_write_json(task_report_path, report.model_dump(mode="json"))
        result["report_path"] = str(task_report_path)
        anomaly_payload = {
            "schema_version": REPORT_SCHEMA_VERSION,
            "generated_at": report.generated_at,
            "task_id": record.task_id,
            "input_path": record.input_path,
            "output_path": record.output_path,
            "summary": report.summary.model_dump(mode="json"),
            "anomalies": [item.model_dump(mode="json") for item in build_anomaly_rows(record)],
            "note": "Anomaly positions come from sampling and do not represent all distorted frames in the video.",
        }
        anomaly_json_path = paths.anomaly_report_path(record.task_id)
        atomic_write_json(anomaly_json_path, anomaly_payload)
        result["anomaly_report_path"] = str(anomaly_json_path)
    if "csv" in formats:
        summary_rows = [build_summary_row(record).model_dump(mode="json")]
        _upsert_csv(
            paths.summary_csv_path(),
            SUMMARY_CSV_FIELDS,
            summary_rows,
            key_field="task_id",
            replace_key_value=record.task_id,
        )
        anomaly_rows = [row.model_dump(mode="json") for row in build_anomaly_rows(record)]
        _upsert_csv(
            paths.anomalies_csv_path(),
            ANOMALY_CSV_FIELDS,
            anomaly_rows,
            key_field="task_id",
            replace_key_value=record.task_id,
            unique_key=False,
        )
        result["summary_csv_path"] = str(paths.summary_csv_path())
        result["anomalies_csv_path"] = str(paths.anomalies_csv_path())
    return result


def load_task_report(paths: AppPaths, task_id: str) -> dict[str, Any] | None:
    path = paths.task_report_path(task_id)
    if not path.exists():
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_summary_json(path: Path, summary_rows: list[SummaryRow]) -> None:
    payload = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "rows": [row.model_dump(mode="json") for row in summary_rows],
    }
    atomic_write_json(path, payload)


def read_summary_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return [dict(row) for row in csv.DictReader(fh)]


def write_anomalies_export(path: Path, rows: list[AnomalyRow]) -> Path:
    """导出异常汇总 CSV（无异常时也写出表头）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [row.model_dump(mode="json") for row in rows]
    atomic_write_text(path, _csv_text(ANOMALY_CSV_FIELDS, payload))
    return path


def read_anomalies_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return [dict(row) for row in csv.DictReader(fh)]
