"""VMAF 统计口径实现（nearest-rank 百分位数）。"""

from __future__ import annotations

import math
from collections.abc import Sequence

from avenc.models.quality_result import (
    FrameScore,
    SegmentVmaf,
    VmafAggregate,
    VmafBackend,
    VmafResult,
)


def nearest_rank_percentile(values: Sequence[float], p: float) -> float:
    """nearest-rank 百分位数。

    规则：排序后取 ``ceil(p * N) - 1`` 对应的零基索引（索引下限为 0）。
    例如 N=100 时 P5 为排序后索引 4 的值。
    """
    if not values:
        raise ValueError("无法对空序列计算百分位数")
    if not (0.0 < p <= 1.0):
        raise ValueError("p 必须位于 (0, 1]")
    ordered = sorted(values)
    n = len(ordered)
    index = max(0, math.ceil(p * n) - 1)
    index = min(index, n - 1)
    return float(ordered[index])


def summarize_frames(frames: Sequence[FrameScore]) -> dict[str, float | int]:
    """对逐帧分数计算 mean / P5 / P1 / frame_count。"""
    if not frames:
        raise ValueError("没有逐帧分数")
    values = [frame.vmaf for frame in frames]
    return {
        "mean_vmaf": sum(values) / len(values),
        "p5_vmaf": nearest_rank_percentile(values, 0.05),
        "p1_vmaf": nearest_rank_percentile(values, 0.01),
        "frame_count": len(values),
    }


def aggregate_vmaf_results(
    segment_inputs: Sequence[tuple[int, float, float, VmafResult]],
    *,
    backend: VmafBackend,
    model: str,
    n_subsample: int,
) -> VmafAggregate:
    """汇总多个样本区间的 VMAF 结果。

    ``segment_inputs`` 每项为 (segment_index, start, duration, VmafResult)。
    - mean_vmaf：所有参与评分帧分数的算术平均值
    - p5_vmaf / p1_vmaf：所有参与评分帧分数的百分位数
    - segment_*：每个抽样区间自身的统计
    """
    if not segment_inputs:
        raise ValueError("没有可汇总的 VMAF 结果")
    all_frames: list[FrameScore] = []
    segments: list[SegmentVmaf] = []
    for index, start, duration, result in segment_inputs:
        frames = result.frames
        if not frames:
            raise ValueError(f"样本区间 {index} 没有逐帧分数")
        summary = summarize_frames(frames)
        segments.append(
            SegmentVmaf(
                index=index,
                start=start,
                duration=duration,
                mean_vmaf=float(summary["mean_vmaf"]),
                p5_vmaf=float(summary["p5_vmaf"]),
                p1_vmaf=float(summary["p1_vmaf"]),
                frame_count=int(summary["frame_count"]),
                n_subsample=n_subsample,
            )
        )
        all_frames.extend(frames)
    overall = summarize_frames(all_frames)
    return VmafAggregate(
        mean_vmaf=float(overall["mean_vmaf"]),
        p5_vmaf=float(overall["p5_vmaf"]),
        p1_vmaf=float(overall["p1_vmaf"]),
        frame_count=int(overall["frame_count"]),
        segments=segments,
        backend=backend,
        model=model,
        n_subsample=n_subsample,
    )


def expected_scored_frames(frame_count: int, n_subsample: int) -> int:
    """给定总帧数与 n_subsample，估算 libvmaf 参与评分的帧数（从第 0 帧开始每 n 帧取一帧）。"""
    if frame_count <= 0:
        return 0
    if n_subsample <= 1:
        return frame_count
    return (frame_count + n_subsample - 1) // n_subsample
