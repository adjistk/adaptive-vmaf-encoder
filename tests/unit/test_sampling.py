from __future__ import annotations

import pytest
from pydantic import ValidationError

from avenc.core.sampler import (
    plan_expanded_samples,
    plan_search_samples,
    plan_verification_samples,
    search_segment_count,
)
from avenc.models.encode_config import SamplingConfig, default_config
from avenc.models.sampling import SamplePlan, SampleSegment

FP = "a" * 64


def test_search_segment_count_table() -> None:
    assert search_segment_count(60.0) == 5
    assert search_segment_count(599.0) == 5
    assert search_segment_count(600.0) == 8
    assert search_segment_count(1800.0) == 8
    assert search_segment_count(3600.0) == 10
    assert search_segment_count(7200.0) == 16
    assert search_segment_count(20000.0) == 16


@pytest.mark.parametrize(
    ("duration", "expected_count"),
    [(599.0, 5), (610.0, 8), (5400.0, 10), (9000.0, 16)],
)
def test_plan_search_counts_and_bounds(duration: float, expected_count: int) -> None:
    config = default_config()
    plan = plan_search_samples(duration, FP, config)
    assert plan.kind == "search"
    assert plan.n_subsample == config.sampling.initial_subsample
    assert 1 <= len(plan.segments) <= expected_count
    for seg in plan.segments:
        assert seg.start >= 0.0
        assert seg.start + seg.duration <= duration + 1e-6
        assert seg.duration == pytest.approx(5.0)
    # 均匀覆盖：首尾跨越大部分时长（避免只取开头）
    if len(plan.segments) > 1:
        assert plan.segments[0].start <= duration * 0.05
        assert plan.segments[-1].start + plan.segments[-1].duration >= duration * 0.9
    # 片段之间满足最小间隔
    for a, b in zip(plan.segments, plan.segments[1:], strict=False):
        assert b.start - (a.start + a.duration) >= config.sampling.min_segment_gap - 0.05


def test_plan_search_short_and_boundary_videos() -> None:
    config = default_config()
    for duration in (0.5, 3.0, 5.0):
        plan = plan_search_samples(duration, FP, config)
        assert len(plan.segments) == 1
        assert plan.segments[0].start == 0.0
        assert plan.segments[0].duration == pytest.approx(duration, abs=1e-3)
        assert plan.segments[0].end <= duration + 1e-6
    for duration in (5.1, 12.0, 25.5, 59.0, 61.0, 119.9):
        plan = plan_search_samples(duration, FP, config)
        assert plan.segments
        for seg in plan.segments:
            assert seg.end <= duration + 1e-6
            assert seg.start >= 0.0
        # 不产生重复起点
        assert len({seg.start for seg in plan.segments}) == len(plan.segments)


def test_plan_search_is_deterministic_and_fingerprinted() -> None:
    config = default_config()
    p1 = plan_search_samples(1234.5, FP, config)
    p2 = plan_search_samples(1234.5, FP, config)
    assert p1.model_dump() == p2.model_dump()
    assert p1.plan_fingerprint == p2.plan_fingerprint
    assert len(p1.plan_fingerprint) == 64
    other_fp = plan_search_samples(1234.5, "b" * 64, config)
    assert other_fp.plan_fingerprint != p1.plan_fingerprint
    assert other_fp.segments == p1.segments


def test_plan_fingerprint_tamper_detection() -> None:
    plan = plan_search_samples(300.0, FP, default_config())
    payload = plan.model_dump(mode="json")
    payload["plan_fingerprint"] = "0" * 64
    with pytest.raises(ValidationError):
        SamplePlan.model_validate(payload)


def test_plan_verification_non_overlap_with_search() -> None:
    config = default_config()
    for duration in (25.0, 75.0, 150.0, 600.0):
        search = plan_search_samples(duration, FP, config)
        verify = plan_verification_samples(duration, FP, config, search)
        assert verify.kind == "verification"
        assert verify.n_subsample == config.sampling.initial_subsample
        assert len(verify.segments) <= config.sampling.verification_segments
        for vseg in verify.segments:
            assert vseg.end <= duration + 1e-6
            for sseg in search.segments:
                assert not vseg.overlaps(sseg), (duration, vseg, sseg)
        for a, b in zip(verify.segments, verify.segments[1:], strict=False):
            assert not a.overlaps(b)


def test_plan_verification_too_short_returns_empty() -> None:
    config = default_config()
    search = plan_search_samples(8.0, FP, config)
    verify = plan_verification_samples(8.0, FP, config, search)
    assert verify.segments == []


def test_plan_expanded_prioritizes_anomalies() -> None:
    config = default_config()
    anomalies = [123.4, 250.0]
    expanded = plan_expanded_samples(600.0, FP, config, anomalies)
    assert expanded.kind == "expanded"
    assert expanded.n_subsample == config.sampling.expanded_subsample == 1
    assert 1 <= len(expanded.segments) <= config.sampling.expanded_segments
    reasons = {seg.reason for seg in expanded.segments}
    assert "anomaly" in reasons and "near_anomaly" in reasons
    anomaly_segments = [seg for seg in expanded.segments if seg.reason == "anomaly"]
    assert any(abs(seg.start - 123.4) < 1e-6 for seg in anomaly_segments)
    assert any(abs(seg.start - 250.0) < 1e-6 for seg in anomaly_segments)
    for seg in expanded.segments:
        assert seg.start >= 0.0 and seg.end <= 600.0 + 1e-6
    for a, b in zip(expanded.segments, expanded.segments[1:], strict=False):
        assert not a.overlaps(b)
    assert [seg.start for seg in expanded.segments] == sorted(seg.start for seg in expanded.segments)
    approx_start = [seg for seg in expanded.segments if seg.reason == "near_anomaly"]
    assert any(abs(seg.start - (250.0 + 5.0)) < 1e-6 for seg in approx_start)


def test_plan_expanded_short_video_is_bounded() -> None:
    config = default_config()
    expanded = plan_expanded_samples(12.0, FP, config, [3.5])
    assert expanded.segments
    for seg in expanded.segments:
        assert seg.end <= 12.0 + 1e-6


def test_expanded_segments_config_bounds() -> None:
    assert SamplingConfig(expanded_segments=30).expanded_segments == 30
    assert SamplingConfig(expanded_segments=50).expanded_segments == 50
    with pytest.raises(ValidationError):
        SamplingConfig(expanded_segments=29)
    with pytest.raises(ValidationError):
        SamplingConfig(expanded_segments=51)
    with pytest.raises(ValidationError):
        SamplingConfig(deterministic=False)


def test_sample_segment_overlap_helper() -> None:
    a = SampleSegment(index=0, start=10.0, duration=5.0)
    b = SampleSegment(index=1, start=15.0, duration=5.0)
    c = SampleSegment(index=2, start=14.9, duration=5.0)
    assert not a.overlaps(b)
    assert a.overlaps(c)
