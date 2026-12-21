"""正式编码后的独立验证与扩大抽样闭环（绝不执行全片 VMAF）。"""

from __future__ import annotations

import time
from pathlib import Path

from avenc.core.anomaly_detector import detect_anomalies
from avenc.core.quality_evaluator import evaluate_verification_samples
from avenc.core.sampler import SampleMaterializer
from avenc.models.encode_config import AppConfig
from avenc.models.media_info import MediaInfo
from avenc.models.quality_result import AnomalyItem, VerificationResult
from avenc.models.sampling import SamplePlan
from avenc.paths import AppPaths
from avenc.services.ffmpeg import FFmpegService
from avenc.services.process_runner import ProcessRunner


def run_verification_stage(
    *,
    config: AppConfig,
    paths: AppPaths,
    runner: ProcessRunner,
    ffmpeg: FFmpegService,
    evaluator: object,
    materializer: SampleMaterializer,
    task_id: str,
    plan: SamplePlan,
    reference_manifest: object,
    output_path: Path,
    output_info: MediaInfo,
    stage: str,
    search_mean_vmaf: float | None,
) -> VerificationResult:
    """执行一次独立验证（verification）或扩大抽样验证（expanded_verification）。"""
    started = time.monotonic()
    if not plan.segments:
        raise ValueError("验证样本计划为空，无法执行验证")
    aggregate = evaluate_verification_samples(
        config=config,
        paths=paths,
        runner=runner,
        ffmpeg=ffmpeg,
        evaluator=evaluator,
        materializer=materializer,
        task_id=task_id,
        plan=plan,
        reference_manifest=reference_manifest,  # type: ignore[arg-type]
        output_path=output_path,
        output_info=output_info,
        workspace_subdir=f"verify_{stage}",
    )
    anomalies, trigger_reasons = detect_anomalies(
        aggregate,
        config,
        stage=stage,
        search_mean_vmaf=search_mean_vmaf,
    )
    diff = (
        abs(search_mean_vmaf - aggregate.mean_vmaf) if search_mean_vmaf is not None else None
    )
    passed = not trigger_reasons
    notes: list[str] = []
    if stage == "expanded_verification" and not passed:
        notes.append(
            "扩大抽样后仍检测到质量异常：保留已完成的正式输出，状态标记为 completed_with_warnings；"
            "未执行全片 VMAF。"
        )
    if anomalies:
        notes.append(
            "异常位置来自抽样，不代表已定位视频中全部失真帧；详见异常清单 JSON/CSV。"
        )
    return VerificationResult(
        stage=stage,  # type: ignore[arg-type]
        n_subsample=plan.n_subsample,
        aggregate=aggregate,
        passed=passed,
        trigger_reasons=trigger_reasons,
        search_verify_diff=round(diff, 4) if diff is not None else None,
        anomalies=anomalies,
        sample_plan_fingerprint=plan.plan_fingerprint,
        elapsed_seconds=round(time.monotonic() - started, 3),
        notes=notes,
    )


def needs_expansion(verification: VerificationResult) -> bool:
    return not verification.passed


def anomaly_starts_from(verification: VerificationResult) -> list[float]:
    starts = [item.start for item in verification.anomalies]
    if starts:
        return starts
    # 没有逐段异常但整体约束/离散度/搜索-验证差异触发时，优先覆盖最低分的若干区间
    segments = sorted(verification.aggregate.segments, key=lambda s: s.mean_vmaf)
    return [seg.start for seg in segments[: max(3, len(segments) // 3)]]


def merge_anomalies(*groups: list[AnomalyItem]) -> list[AnomalyItem]:
    seen: set[tuple[str, int, float, str]] = set()
    merged: list[AnomalyItem] = []
    for group in groups:
        for item in group:
            key = (item.stage, item.segment_index, round(item.start, 3), item.reason)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    merged.sort(key=lambda item: (item.stage, item.start))
    return merged
