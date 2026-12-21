from __future__ import annotations

from avenc.core.cq_search import BoundedQualitySearch
from avenc.encoders.hevc_nvenc import HevcNvencAdapter
from avenc.encoders.hevc_videotoolbox import HevcVideoToolboxAdapter
from avenc.errors import EvaluatorError
from avenc.models.encode_config import AppConfig
from avenc.models.quality_result import (
    CandidateResult,
    SearchStatus,
    VmafAggregate,
)


def _candidate(
    native: int,
    *,
    mean: float,
    p5: float,
    sample_bytes: int,
    config: AppConfig,
) -> CandidateResult:
    passed = mean >= config.quality.target_vmaf - 1e-9 and (
        config.quality.p5_minimum is None or p5 >= config.quality.p5_minimum - 1e-9
    )
    fail_reasons: list[str] = []
    if mean < config.quality.target_vmaf - 1e-9:
        fail_reasons.append("mean below target")
    if config.quality.p5_minimum is not None and p5 < config.quality.p5_minimum - 1e-9:
        fail_reasons.append("p5 below minimum")
    return CandidateResult(
        quality_value=float(native),
        sample_bytes=sample_bytes,
        segment_bytes=[sample_bytes],
        total_duration=25.0,
        avg_bitrate_kbps=100.0,
        vmaf=VmafAggregate(
            mean_vmaf=mean,
            p5_vmaf=p5,
            p1_vmaf=min(p5, mean - 1.0),
            frame_count=75,
            backend="cpu",
            model="version=vmaf_v0.6.1",
            n_subsample=2,
        ),
        passed=passed,
        fail_reasons=fail_reasons,
    )


def test_nvenc_search_selects_smallest_passing_candidate(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    requested: list[int] = []

    # NVENC：CQ 越小质量越高、样本体积越大；CQ 越大质量越低、体积越小
    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        mean = 100.0 - 0.25 * native
        return _candidate(native, mean=mean, p5=mean - 3.0, sample_bytes=(50 - native) * 10_000, config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.status == SearchStatus.FOUND
    assert result.selected is not None
    assert result.selected.quality_value == 20.0
    assert result.selected.sample_bytes == 300_000
    assert result.attempts == len(requested) == 3
    assert requested[0] == 24  # 初始参数
    assert all(10 <= q <= 45 for q in requested)
    assert all(c.passed for c in result.candidates if c.quality_value == 20.0)
    # 选中的是“满足约束且样本体积最小”的候选，而不是最高质量候选
    passing = [c for c in result.candidates if c.passed]
    assert result.selected.sample_bytes == min(c.sample_bytes for c in passing)
    selected_native = int(result.selected.quality_value)
    # 选中参数附近的更低质量候选要么未测试/未通过
    for cand in result.candidates:
        if cand.passed and int(cand.quality_value) > selected_native:
            assert cand.sample_bytes >= result.selected.sample_bytes


def test_videotoolbox_reversed_direction_is_handled(config: AppConfig) -> None:
    adapter = HevcVideoToolboxAdapter(config)
    requested: list[int] = []

    # VideoToolbox：QScale 越大质量越高、样本体积越大（与 NVENC 数值方向相反）
    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        mean = 70.0 + 0.3 * native
        return _candidate(native, mean=mean, p5=mean - 3.0, sample_bytes=(native - 20) * 10_000, config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.status == SearchStatus.FOUND
    assert result.selected is not None
    assert result.selected.quality_value == 84.0
    assert result.attempts == len(requested) <= result.max_attempts
    assert all(30 <= q <= 90 for q in requested)
    passing = [c for c in result.candidates if c.passed]
    assert result.selected.sample_bytes == min(c.sample_bytes for c in passing)


def test_search_respects_max_attempts(config: AppConfig) -> None:
    config.search.max_attempts = 2
    adapter = HevcNvencAdapter(config)
    requested: list[int] = []

    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        mean = 100.0 - 0.25 * native
        return _candidate(native, mean=mean, p5=mean - 3.0, sample_bytes=(50 - native) * 10_000, config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.max_attempts == 2
    assert result.attempts == 2
    assert len(requested) == 2
    assert result.selected is not None
    assert result.selected.quality_value == 17.0
    # 预算耗尽后不再发起新的候选评估
    assert requested == [24, 17]


def test_search_quality_target_unreachable_keeps_best_quality(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    requested: list[int] = []

    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        mean = 90.0 - 0.1 * native  # 最高约 89 -> 永远达不到目标 95
        return _candidate(native, mean=mean, p5=mean - 3.0, sample_bytes=(50 - native) * 10_000, config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.status == SearchStatus.QUALITY_TARGET_UNREACHABLE
    assert result.selected is None
    assert result.best_quality is not None
    assert result.best_quality.quality_value == 10.0
    assert result.attempts <= result.max_attempts
    assert all(10 <= q <= 45 for q in requested)
    assert result.best_quality.vmaf.mean_vmaf == max(c.vmaf.mean_vmaf for c in result.candidates)


def test_search_non_monotonic_result_marks_unstable(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    requested: list[int] = []

    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        table = {24: 90.0, 17: 95.8, 20: 97.0, 18: 80.0}
        mean = table.get(native, 94.0)
        return _candidate(native, mean=mean, p5=mean - 3.0, sample_bytes=max(1000, (50 - native) * 10_000), config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.status == SearchStatus.SEARCH_UNSTABLE
    assert result.selected is None
    assert result.unstable_reason
    assert any(ev.get("type") == "non_monotonic" for ev in result.unstable_events)
    assert requested[:3] == [24, 17, 20]
    assert result.attempts <= result.max_attempts
    assert result.candidates  # 已评估候选仍保留供报告审计


def test_search_constraint_inversion_retests_neighbor_once(config: AppConfig) -> None:
    config.quality.target_vmaf = 95.0
    config.quality.p5_minimum = 93.0
    config.quality.tolerance = 0.3
    adapter = HevcNvencAdapter(config)
    requested: list[int] = []

    class _ForceHigherQualityProbe(BoundedQualitySearch):
        """初始 24 通过后，强制下一次探测更高质量参数 20（跳过 45~24 的中点 34）。"""

        def _midpoint(self, a: int, b: int) -> int | None:
            if {a, b} == {45, 24}:
                return 20
            return super()._midpoint(a, b)

    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        sample_bytes = 5000 + (30 - native) * 200
        if native == 24:
            return _candidate(native, mean=98.0, p5=96.0, sample_bytes=sample_bytes, config=config)
        if native == 20:
            # 更高质量参数（native 更小）因 P5 偶发不达标，而更低质量 24 通过 → 约束反转
            return _candidate(native, mean=97.8, p5=90.0, sample_bytes=sample_bytes, config=config)
        if native == 22:
            return _candidate(native, mean=97.6, p5=95.0, sample_bytes=sample_bytes, config=config)
        return _candidate(native, mean=97.8, p5=96.0, sample_bytes=sample_bytes, config=config)

    result = _ForceHigherQualityProbe(adapter, config, evaluate).run()
    assert requested[:3] == [24, 20, 22]
    inversion_events = [
        ev for ev in result.unstable_events if ev.get("type") == "constraint_inversion"
    ]
    assert inversion_events
    assert inversion_events[0]["passing_native"] == 24
    assert inversion_events[0]["failing_higher_quality_native"] == 20
    assert result.attempts == len(requested) <= result.max_attempts
    assert result.status == SearchStatus.FOUND
    assert any("约束响应反转" in note for note in result.search_notes)


def test_search_evaluation_error_marks_unstable_without_fake_optimal(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)

    def evaluate(native: int) -> CandidateResult:
        raise EvaluatorError("vmaf_failed", "synthetic VMAF failure")

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.status == SearchStatus.SEARCH_UNSTABLE
    assert result.selected is None
    assert "vmaf_failed" in (result.unstable_reason or "")
    assert result.candidates == []


def test_search_never_requests_out_of_bounds(config: AppConfig) -> None:
    config.search.max_attempts = 20
    adapter = HevcNvencAdapter(config)
    requested: list[int] = []

    def evaluate(native: int) -> CandidateResult:
        requested.append(native)
        # 任意非单调噪声响应
        mean = 95.0 + ((native * 37) % 7) - 3.0
        return _candidate(native, mean=mean, p5=mean - 4.0, sample_bytes=10000 + native, config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert requested
    assert all(10 <= q <= 45 for q in requested)
    assert result.attempts <= 20
    assert len(set(requested)) == len(requested)


def test_search_does_not_reencode_same_candidate(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    calls: list[int] = []

    def evaluate(native: int) -> CandidateResult:
        calls.append(native)
        mean = 100.0 - 0.25 * native
        return _candidate(native, mean=mean, p5=mean - 3.0, sample_bytes=(50 - native) * 10_000, config=config)

    result = BoundedQualitySearch(adapter, config, evaluate).run()
    assert result.status == SearchStatus.FOUND
    assert len(calls) == len(set(calls))
    assert result.attempts == len(calls)


def test_search_bounds_recorded_in_result(config: AppConfig) -> None:
    adapter = HevcVideoToolboxAdapter(config)
    result = BoundedQualitySearch(adapter, config, lambda q: _candidate(q, mean=96.0, p5=93.0, sample_bytes=1000, config=config)).run()
    assert result.bounds["param_name"] == "quality"
    assert result.bounds["higher_native_is_higher_quality"] is True
    assert (result.bounds["min_value"], result.bounds["max_value"]) == (30, 90)
    assert result.vmaf_backend == "cpu"
