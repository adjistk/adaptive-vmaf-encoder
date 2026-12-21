"""报告数据结构。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from avenc import REPORT_SCHEMA_VERSION


class SummaryRow(BaseModel):
    task_id: str
    timestamp: str = ""
    input_path: str = ""
    output_path: str = ""
    status: str = ""
    encoder: str = ""
    quality_parameter: str = ""
    quality_value: float | None = None
    vmaf_backend: str = ""
    target_vmaf: float | None = None
    p5_minimum: float | None = None
    search_mean_vmaf: float | None = None
    search_p5_vmaf: float | None = None
    search_sample_bytes: int | None = None
    verification_mean_vmaf: float | None = None
    verification_p5_vmaf: float | None = None
    verification_p1_vmaf: float | None = None
    expanded_mean_vmaf: float | None = None
    expanded_p5_vmaf: float | None = None
    expanded_p1_vmaf: float | None = None
    verification_sampling_coverage: str = ""
    expanded_sampling_coverage: str = ""
    output_size_bytes: int | None = None
    sample_proxy_note: str = "sample_bytes is an estimated proxy for final output size, not a guarantee"
    anomaly_count: int = 0
    quality_satisfied: bool | None = None
    quality_warning: bool = False
    degraded_best_effort: bool = False
    search_status: str = ""
    verification_passed: bool | None = None
    error_code: str = ""
    error_message: str = ""
    elapsed_seconds: float | None = None


class AnomalyRow(BaseModel):
    task_id: str
    input_path: str
    output_path: str
    encoder: str
    quality_parameter: str
    quality_value: float | None = None
    target_vmaf: float | None = None
    p5_minimum: float | None = None
    verification_mean_vmaf: float | None = None
    verification_p5_vmaf: float | None = None
    verification_p1_vmaf: float | None = None
    expanded_mean_vmaf: float | None = None
    expanded_p5_vmaf: float | None = None
    expanded_p1_vmaf: float | None = None
    stage: str
    segment_index: int | None = None
    start_seconds: float | None = None
    duration_seconds: float | None = None
    segment_mean_vmaf: float | None = None
    segment_p5_vmaf: float | None = None
    reason: str
    sampling_coverage: str = ""
    note: str = (
        "Anomaly positions are derived from sampling and do not represent all "
        "distorted frames in the video."
    )


class TaskReport(BaseModel):
    schema_version: int = REPORT_SCHEMA_VERSION
    generated_at: str
    task: dict[str, Any]
    summary: SummaryRow
    search: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    expanded_verification: dict[str, Any] | None = None
    anomalies: list[dict[str, Any]] = Field(default_factory=list)
    notes: list[str] = Field(
        default_factory=lambda: [
            "Sample bytes are an estimated proxy for final output size, not a strict guarantee.",
            "Best parameter means the best among tested candidates under the fixed sample set, "
            "encoder build and attempt budget; it is not a global optimum.",
            "Anomaly positions come from sampling and do not identify every distorted frame.",
        ]
    )
