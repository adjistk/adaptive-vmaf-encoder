"""质量约束判定与异常检测（Mean / P5 / P1、分段分数、抽样覆盖）。"""

from __future__ import annotations

from avenc.models.encode_config import AppConfig
from avenc.models.quality_result import AnomalyItem, VmafAggregate

StageLiteral = str


def constraint_failures(aggregate: VmafAggregate, config: AppConfig) -> list[str]:
    """整体质量约束判定：Mean >= target_vmaf，P5 >= p5_minimum（P1 仅记录）。"""
    reasons: list[str] = []
    if aggregate.mean_vmaf < config.quality.target_vmaf - 1e-9:
        reasons.append(
            f"mean_vmaf_below_target: {aggregate.mean_vmaf:.3f} < {config.quality.target_vmaf}"
        )
    if config.quality.p5_minimum is not None and aggregate.p5_vmaf < config.quality.p5_minimum - 1e-9:
        reasons.append(
            f"p5_below_minimum: {aggregate.p5_vmaf:.3f} < {config.quality.p5_minimum}"
        )
    return reasons


def detect_segment_anomalies(
    aggregate: VmafAggregate,
    config: AppConfig,
    *,
    stage: str,
) -> list[AnomalyItem]:
    anomalies: list[AnomalyItem] = []
    target = config.quality.target_vmaf
    p5_min = config.quality.p5_minimum
    for seg in aggregate.segments:
        reasons: list[str] = []
        if seg.mean_vmaf < target - 1e-9:
            reasons.append(f"segment_mean_below_target ({seg.mean_vmaf:.3f} < {target})")
        if p5_min is not None and seg.p5_vmaf < p5_min - 1e-9:
            reasons.append(f"segment_p5_below_minimum ({seg.p5_vmaf:.3f} < {p5_min})")
        if reasons:
            anomalies.append(
                AnomalyItem(
                    stage=stage,  # type: ignore[arg-type]
                    segment_index=seg.index,
                    start=seg.start,
                    duration=seg.duration,
                    mean_vmaf=round(seg.mean_vmaf, 4),
                    p5_vmaf=round(seg.p5_vmaf, 4),
                    p1_vmaf=round(seg.p1_vmaf, 4),
                    reason="; ".join(reasons),
                    n_subsample=aggregate.n_subsample,
                )
            )
    return anomalies


def segment_spread(aggregate: VmafAggregate) -> float:
    if not aggregate.segments:
        return 0.0
    means = [seg.mean_vmaf for seg in aggregate.segments]
    return max(means) - min(means)


def detect_anomalies(
    aggregate: VmafAggregate,
    config: AppConfig,
    *,
    stage: str,
    search_mean_vmaf: float | None = None,
) -> tuple[list[AnomalyItem], list[str]]:
    """检测验证/扩大抽样阶段的异常与触发原因。返回 (异常清单, 触发原因列表)。"""
    reasons: list[str] = []
    anomalies = detect_segment_anomalies(aggregate, config, stage=stage)
    if aggregate.mean_vmaf < config.quality.target_vmaf - 1e-9:
        reasons.append(
            f"verification_mean_below_target: {aggregate.mean_vmaf:.3f} < {config.quality.target_vmaf}"
        )
    if config.quality.p5_minimum is not None and aggregate.p5_vmaf < config.quality.p5_minimum - 1e-9:
        reasons.append(f"verification_p5_below_minimum: {aggregate.p5_vmaf:.3f} < {config.quality.p5_minimum}")
    spread = segment_spread(aggregate)
    if spread > config.verification.segment_spread_threshold:
        reasons.append(
            f"segment_spread_too_large: {spread:.3f} > {config.verification.segment_spread_threshold}"
        )
    if search_mean_vmaf is not None:
        diff = abs(search_mean_vmaf - aggregate.mean_vmaf)
        if diff > config.verification.search_verify_diff_threshold:
            reasons.append(
                f"search_verify_diff_too_large: |{search_mean_vmaf:.3f} - {aggregate.mean_vmaf:.3f}| = {diff:.3f} > "
                f"{config.verification.search_verify_diff_threshold}"
            )
    if anomalies:
        reasons.append(f"anomalous_segments_detected: {len(anomalies)}")
    elif reasons and aggregate.segments:
        # 仅由整体约束/离散度/搜索-验证差异触发时，用最低分片段承载异常定位信息
        worst = min(aggregate.segments, key=lambda seg: seg.mean_vmaf)
        anomalies.append(
            AnomalyItem(
                stage=stage,  # type: ignore[arg-type]
                segment_index=worst.index,
                start=worst.start,
                duration=worst.duration,
                mean_vmaf=round(worst.mean_vmaf, 4),
                p5_vmaf=round(worst.p5_vmaf, 4),
                p1_vmaf=round(worst.p1_vmaf, 4),
                reason="; ".join(reasons),
                n_subsample=aggregate.n_subsample,
            )
        )
    return anomalies, reasons


def sampling_coverage_summary(total_duration: float, sampled_duration: float, segment_count: int) -> str:
    pct = (sampled_duration / total_duration * 100.0) if total_duration > 0 else 0.0
    return f"{segment_count} segments, {sampled_duration:.1f}s sampled ({pct:.2f}% of {total_duration:.1f}s)"
