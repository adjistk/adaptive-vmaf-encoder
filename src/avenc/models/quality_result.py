"""质量评估、搜索结果、验证与异常数据模型。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

VmafBackend = Literal["cpu", "cuda"]


class FrameScore(BaseModel):
    frame_num: int
    pts: float | None = None
    vmaf: float


class SegmentVmaf(BaseModel):
    index: int
    start: float
    duration: float
    mean_vmaf: float
    p5_vmaf: float
    p1_vmaf: float
    frame_count: int
    n_subsample: int = 1


class VmafAggregate(BaseModel):
    mean_vmaf: float
    p5_vmaf: float
    p1_vmaf: float
    frame_count: int
    segments: list[SegmentVmaf] = Field(default_factory=list)
    backend: VmafBackend
    model: str
    n_subsample: int


class VmafResult(BaseModel):
    backend: VmafBackend
    model: str
    n_subsample: int
    reference_path: str
    distorted_path: str
    frames: list[FrameScore] = Field(default_factory=list)
    pooled_metrics: dict[str, float] = Field(default_factory=dict)
    log_path: str = ""
    decoder: str = "software"
    pts_normalization: str = "setpts=PTS-STARTPTS on both inputs"
    pixel_format: str | None = None
    duration_seconds: float = 0.0
    created_at: str = ""
    raw_command: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @property
    def frame_count(self) -> int:
        return len(self.frames)


class CandidateResult(BaseModel):
    quality_value: float
    sample_bytes: int
    segment_bytes: list[int] = Field(default_factory=list)
    total_duration: float = 0.0
    avg_bitrate_kbps: float = 0.0
    vmaf: VmafAggregate
    passed: bool = False
    fail_reasons: list[str] = Field(default_factory=list)
    cached: bool = False
    elapsed_seconds: float = 0.0
    encoder_args_digest: str = ""
    sample_plan_fingerprint: str = ""


class SearchStatus(StrEnum):
    FOUND = "found"
    QUALITY_TARGET_UNREACHABLE = "quality_target_unreachable"
    SEARCH_UNSTABLE = "search_unstable"


class SearchResult(BaseModel):
    status: SearchStatus
    encoder: str
    vmaf_backend: VmafBackend
    target_vmaf: float
    tolerance: float
    p5_minimum: float | None = None
    attempts: int = 0
    max_attempts: int = 0
    candidates: list[CandidateResult] = Field(default_factory=list)
    selected: CandidateResult | None = None
    best_quality: CandidateResult | None = None
    unstable_reason: str | None = None
    unstable_events: list[dict[str, Any]] = Field(default_factory=list)
    bounds: dict[str, Any] = Field(default_factory=dict)
    sample_plan_fingerprint: str = ""
    search_notes: list[str] = Field(default_factory=list)
    elapsed_seconds: float = 0.0


class AnomalyItem(BaseModel):
    stage: Literal["search", "verification", "expanded_verification"]
    segment_index: int
    start: float
    duration: float
    mean_vmaf: float | None = None
    p5_vmaf: float | None = None
    p1_vmaf: float | None = None
    reason: str
    n_subsample: int = 1


class VerificationResult(BaseModel):
    stage: Literal["verification", "expanded_verification"]
    n_subsample: int
    aggregate: VmafAggregate
    passed: bool
    trigger_reasons: list[str] = Field(default_factory=list)
    search_verify_diff: float | None = None
    anomalies: list[AnomalyItem] = Field(default_factory=list)
    sample_plan_fingerprint: str = ""
    elapsed_seconds: float = 0.0
    notes: list[str] = Field(default_factory=list)
