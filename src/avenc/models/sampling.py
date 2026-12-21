"""抽样方案与样本缓存数据模型。"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field, model_validator

SampleKind = Literal["search", "verification", "expanded"]


class SampleSegment(BaseModel):
    index: int
    start: float = Field(ge=0.0)
    duration: float = Field(gt=0.0)
    frame_count: int | None = Field(default=None, ge=0)
    reason: str = "uniform"

    @property
    def end(self) -> float:
        return self.start + self.duration

    def overlaps(self, other: SampleSegment) -> bool:
        return self.start < other.end and other.start < self.end


def compute_plan_fingerprint(
    kind: str,
    source_fingerprint: str,
    segment_duration: float,
    n_subsample: int,
    segments: list[SampleSegment],
) -> str:
    payload = {
        "kind": kind,
        "source_fingerprint": source_fingerprint,
        "segment_duration": round(segment_duration, 6),
        "n_subsample": n_subsample,
        "segments": [
            [seg.index, round(seg.start, 6), round(seg.duration, 6)] for seg in segments
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SamplePlan(BaseModel):
    kind: SampleKind
    source_fingerprint: str
    segment_duration: float
    n_subsample: int = 2
    segments: list[SampleSegment] = Field(default_factory=list)
    plan_fingerprint: str = ""

    @model_validator(mode="after")
    def _fill_fingerprint(self) -> SamplePlan:
        expected = compute_plan_fingerprint(
            self.kind, self.source_fingerprint, self.segment_duration, self.n_subsample, self.segments
        )
        if self.plan_fingerprint and self.plan_fingerprint != expected:
            raise ValueError("plan_fingerprint 与样本清单内容不一致")
        self.plan_fingerprint = expected
        return self

    @property
    def total_duration(self) -> float:
        return sum(seg.duration for seg in self.segments)


class CachedSample(BaseModel):
    index: int
    start: float
    duration: float
    frame_count: int | None = None
    reference_path: str | None = None
    reference_codec: str | None = None
    reason: str = "uniform"


class SampleManifest(BaseModel):
    schema_version: int = 1
    source_fingerprint: str
    plan_fingerprint: str
    kind: SampleKind
    segment_duration: float
    n_subsample: int
    segments: list[CachedSample] = Field(default_factory=list)
    created_at: str
    tool_version: str
