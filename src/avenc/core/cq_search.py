"""CQ / Quality 有边界自适应搜索。

搜索目标：在所有已测试候选中，选择满足 Mean VMAF 与 P5 约束且抽样体积代理值最小的参数。
- 搜索器只使用适配器的 ``quality_order()`` 统一质量排序坐标，不假设原生数值方向。
- 有界：候选严格位于适配器搜索边界 [min, max] 内。
- 次数受限：任何评估（包括非单调确认）都计入 max_attempts。
- 非单调：发现超出 monotonicity_tolerance 的反向波动时，最多做有限邻近验证；
  仍不稳定则返回 search_unstable，不把未充分验证的参数称为最佳。
- 无解：没有候选满足约束时返回 quality_target_unreachable 并保留质量最好的已测候选。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import cast

from avenc.encoders.base import BaseEncoderAdapter
from avenc.errors import EvaluatorError
from avenc.models.encode_config import AppConfig
from avenc.models.quality_result import CandidateResult, SearchResult, SearchStatus

EvaluateFn = Callable[[int], CandidateResult]


class BoundedQualitySearch:
    def __init__(
        self,
        adapter: BaseEncoderAdapter,
        config: AppConfig,
        evaluate_fn: EvaluateFn,
        *,
        vmaf_backend: str = "cpu",
        sample_plan_fingerprint: str = "",
    ) -> None:
        self.adapter = adapter
        self.config = config
        self.evaluate_fn = evaluate_fn
        self.vmaf_backend = vmaf_backend
        self.sample_plan_fingerprint = sample_plan_fingerprint
        self.bounds = adapter.get_search_bounds()
        self.max_attempts = self.bounds.max_attempts
        self.attempts = 0
        self.evaluated: dict[int, CandidateResult] = {}
        self.events: list[dict[str, object]] = []
        self.notes: list[str] = []
        self.eval_failure: EvaluatorError | None = None

    def _order(self, native: int) -> float:
        return self.adapter.quality_order(native)

    def _in_bounds(self, native: int) -> bool:
        return self.bounds.min_value <= native <= self.bounds.max_value

    @staticmethod
    def _midpoint(a: int, b: int) -> int | None:
        if abs(a - b) <= 1:
            return None
        mid = (a + b) // 2
        if mid == a or mid == b:
            return None
        if a < b:
            return mid if a < mid < b else None
        return mid if b < mid < a else None

    def _eval_native(self, native: int) -> CandidateResult | None:
        native = int(native)
        if native in self.evaluated:
            return self.evaluated[native]
        if not self._in_bounds(native):
            raise ValueError(f"候选参数 {native} 超出搜索边界 [{self.bounds.min_value}, {self.bounds.max_value}]")
        if self.attempts >= self.max_attempts:
            return None
        self.attempts += 1
        try:
            candidate = self.evaluate_fn(native)
        except EvaluatorError as exc:
            self.eval_failure = exc
            self.notes.append(f"候选参数 {native} 的 VMAF 评估失败：{exc.code}: {exc.message}")
            return None
        self.evaluated[native] = candidate
        return candidate

    def _detect_inversion(self) -> dict[str, object] | None:
        items = sorted(self.evaluated.items(), key=lambda kv: self._order(int(kv[0])))
        tolerance = self.config.search.monotonicity_tolerance
        worst: dict[str, object] | None = None
        for i in range(len(items)):
            qa, ca = items[i]
            for j in range(i + 1, len(items)):
                qb, cb = items[j]
                drop = ca.vmaf.mean_vmaf - cb.vmaf.mean_vmaf
                if drop > tolerance:
                    if worst is None or drop > cast(float, worst["drop"]):
                        worst = {
                            "type": "non_monotonic",
                            "low_quality_native": int(qa),
                            "high_quality_native": int(qb),
                            "low_quality_mean_vmaf": round(ca.vmaf.mean_vmaf, 4),
                            "high_quality_mean_vmaf": round(cb.vmaf.mean_vmaf, 4),
                            "drop": round(drop, 4),
                            "tolerance": tolerance,
                        }
        return worst

    def run(self) -> SearchResult:
        started = time.monotonic()
        bounds = self.bounds
        # 低质量端 native：NVENC 为 max_cq，VideoToolbox 为 min_quality
        if bounds.higher_native_is_higher_quality:
            low_quality_native = bounds.min_value
            high_quality_native = bounds.max_value
        else:
            low_quality_native = bounds.max_value
            high_quality_native = bounds.min_value

        target = self.config.quality.target_vmaf
        tolerance = self.config.quality.tolerance
        p5_min = self.config.quality.p5_minimum

        best_pass: CandidateResult | None = None
        worst_fail: CandidateResult | None = None
        best_quality: CandidateResult | None = None
        constraint_inversion: dict[str, object] | None = None
        unstable_reason: str | None = None
        unreachable = False

        def consider(candidate: CandidateResult) -> None:
            nonlocal best_pass, worst_fail, best_quality, constraint_inversion
            native = int(candidate.quality_value)
            if candidate.passed:
                if best_pass is None:
                    best_pass = candidate
                else:
                    old_key = (
                        best_pass.sample_bytes,
                        -best_pass.vmaf.mean_vmaf,
                        -self._order(int(best_pass.quality_value)),
                    )
                    new_key = (
                        candidate.sample_bytes,
                        -candidate.vmaf.mean_vmaf,
                        -self._order(native),
                    )
                    if new_key < old_key:
                        best_pass = candidate
            else:
                if worst_fail is None or self._order(native) > self._order(int(worst_fail.quality_value)):
                    worst_fail = candidate
            if best_quality is None:
                best_quality = candidate
            else:
                old = (best_quality.vmaf.mean_vmaf, self._order(int(best_quality.quality_value)))
                new = (candidate.vmaf.mean_vmaf, self._order(native))
                if new > old:
                    best_quality = candidate
            # 更高质量参数反而未通过约束，而更低质量参数通过：约束响应非单调
            if (
                not candidate.passed
                and best_pass is not None
                and native != int(best_pass.quality_value)
                and self._order(native) > self._order(int(best_pass.quality_value)) + 1e-9
            ):
                constraint_inversion = {
                    "type": "constraint_inversion",
                    "passing_native": int(best_pass.quality_value),
                    "failing_higher_quality_native": native,
                    "passing_mean_vmaf": round(best_pass.vmaf.mean_vmaf, 4),
                    "failing_mean_vmaf": round(candidate.vmaf.mean_vmaf, 4),
                    "failing_reasons": list(candidate.fail_reasons),
                }

        initial = int(bounds.initial_value)
        first = self._eval_native(initial)
        if first is not None:
            consider(first)

        while self.eval_failure is None and unstable_reason is None:
            if constraint_inversion is not None:
                inversion_event = dict(constraint_inversion)
                self.events.append(inversion_event)
                passing_native = int(cast(int, inversion_event["passing_native"]))
                failing_native = int(cast(int, inversion_event["failing_higher_quality_native"]))
                confirm = self._midpoint(passing_native, failing_native)
                resolved = False
                if (
                    confirm is not None
                    and confirm not in self.evaluated
                    and self.attempts < self.max_attempts
                ):
                    self.notes.append(
                        f"检测到约束响应反转（参数 {passing_native} 通过而更高画质参数 "
                        f"{failing_native} 未通过约束），使用邻近参数 {confirm} 做有限验证"
                    )
                    constraint_inversion = None
                    neighbor = self._eval_native(confirm)
                    if neighbor is not None:
                        consider(neighbor)
                        resolved = constraint_inversion is None and neighbor.passed
                    if self.eval_failure is not None:
                        break
                if resolved and constraint_inversion is None:
                    continue
                if constraint_inversion is not None:
                    self.events.append(dict(constraint_inversion))
                    inversion_event = dict(constraint_inversion)
                unstable_reason = (
                    f"约束响应非单调：参数 {inversion_event['failing_higher_quality_native']} "
                    f"（更高质量）未通过而 {inversion_event['passing_native']} 通过"
                )
                break

            inversion = self._detect_inversion()
            if inversion is not None:
                self.events.append(dict(inversion))
                q_low = cast(int, inversion["low_quality_native"])
                q_high = cast(int, inversion["high_quality_native"])
                confirm = self._midpoint(q_low, q_high)
                confirmed_this_round = False
                if (
                    confirm is not None
                    and confirm not in self.evaluated
                    and self.attempts < self.max_attempts
                ):
                    self.notes.append(
                        f"检测到非单调波动（{q_low} -> {q_high}，Mean VMAF 下降 {inversion['drop']}），"
                        f"使用邻近参数 {confirm} 做有限验证"
                    )
                    neighbor = self._eval_native(confirm)
                    if neighbor is not None:
                        consider(neighbor)
                        confirmed_this_round = self._detect_inversion() is None and constraint_inversion is None
                if self.eval_failure is not None:
                    break
                if not confirmed_this_round:
                    unstable_reason = (
                        f"质量参数非单调：native {q_low} -> {q_high} 时 Mean VMAF 反向下降 "
                        f"{inversion['drop']}，超过单调性容差 {self.config.search.monotonicity_tolerance}"
                    )
                    break
                continue

            if best_pass is not None:
                if best_pass.vmaf.mean_vmaf - target <= tolerance + 1e-9 and (
                    p5_min is None or best_pass.vmaf.p5_vmaf >= p5_min
                ):
                    self.notes.append(
                        f"候选 {int(best_pass.quality_value)} 的 Mean VMAF {best_pass.vmaf.mean_vmaf:.3f} "
                        f"已进入目标 {target} ± 容差 {tolerance} 范围，停止搜索"
                    )
                    break
                lower_native = int(worst_fail.quality_value) if worst_fail is not None else low_quality_native
                best_native = int(best_pass.quality_value)
                mid = self._midpoint(lower_native, best_native)
                if mid is None:
                    # 区间收敛；若低质量边界尚未测试且仍有预算，测试边界
                    if (
                        worst_fail is None
                        and low_quality_native != best_native
                        and low_quality_native not in self.evaluated
                        and self.attempts < self.max_attempts
                    ):
                        mid = low_quality_native
                    else:
                        break
                if mid in self.evaluated:
                    break
                candidate = self._eval_native(mid)
                if candidate is None:
                    break
                consider(candidate)
                continue

            # 尚无满足约束的候选：向更高质量方向有界推进
            if high_quality_native in self.evaluated:
                unreachable = True
                break
            upper_fail_native = (
                int(worst_fail.quality_value) if worst_fail is not None else int(initial)
            )
            mid = self._midpoint(upper_fail_native, high_quality_native)
            if mid is None:
                mid = high_quality_native
            if mid in self.evaluated or self.attempts >= self.max_attempts:
                break
            candidate = self._eval_native(mid)
            if candidate is None:
                break
            consider(candidate)

        # ---- 汇总结果 ----
        candidates_sorted = sorted(
            self.evaluated.values(), key=lambda c: self._order(int(c.quality_value))
        )
        status: SearchStatus
        selected: CandidateResult | None = None
        if self.eval_failure is not None:
            status = SearchStatus.SEARCH_UNSTABLE
            unstable_reason = unstable_reason or (
                f"候选评估失败：{self.eval_failure.code}: {self.eval_failure.message}"
            )
        elif unstable_reason is not None:
            status = SearchStatus.SEARCH_UNSTABLE
        elif best_pass is not None:
            status = SearchStatus.FOUND
            selected = best_pass
        else:
            status = SearchStatus.QUALITY_TARGET_UNREACHABLE
            if not unreachable:
                self.notes.append(
                    f"在最大尝试次数 {self.max_attempts} 内未找到满足约束的候选"
                )
            else:
                self.notes.append(
                    f"已测试最高质量边界参数 {high_quality_native} 仍未满足目标约束，判定质量目标不可达"
                )

        elapsed = time.monotonic() - started
        return SearchResult(
            status=status,
            encoder=self.adapter.name,
            vmaf_backend=self.vmaf_backend,  # type: ignore[arg-type]
            target_vmaf=target,
            tolerance=tolerance,
            p5_minimum=p5_min,
            attempts=self.attempts,
            max_attempts=self.max_attempts,
            candidates=candidates_sorted,
            selected=selected,
            best_quality=best_quality,
            unstable_reason=unstable_reason,
            unstable_events=self.events,
            bounds={
                "param_name": bounds.param_name,
                "min_value": bounds.min_value,
                "max_value": bounds.max_value,
                "initial_value": bounds.initial_value,
                "higher_native_is_higher_quality": bounds.higher_native_is_higher_quality,
            },
            sample_plan_fingerprint=self.sample_plan_fingerprint,
            search_notes=self.notes,
            elapsed_seconds=round(elapsed, 3),
        )
