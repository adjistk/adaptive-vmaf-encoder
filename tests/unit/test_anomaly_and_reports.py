from __future__ import annotations

import csv
import json
from pathlib import Path

from avenc.core.anomaly_detector import (
    constraint_failures,
    detect_anomalies,
    detect_segment_anomalies,
    sampling_coverage_summary,
    segment_spread,
)
from avenc.core.reports import (
    ANOMALY_CSV_FIELDS,
    SUMMARY_CSV_FIELDS,
    build_anomaly_rows,
    build_summary_row,
    read_anomalies_csv,
    write_anomalies_export,
)
from avenc.models.encode_config import default_config
from avenc.models.quality_result import SegmentVmaf, VmafAggregate
from avenc.models.task import TaskRecord, TaskStatus


def _aggregate(values: list[tuple[float, float, float]]) -> VmafAggregate:
    segments = [
        SegmentVmaf(
            index=idx,
            start=10.0 + idx * 20.0,
            duration=5.0,
            mean_vmaf=mean,
            p5_vmaf=p5,
            p1_vmaf=min(p1, p5),
            frame_count=75,
            n_subsample=2,
        )
        for idx, (mean, p5, p1) in enumerate(values)
    ]
    means = [s.mean_vmaf for s in segments]
    p5s = [s.p5_vmaf for s in segments]
    p1s = [s.p1_vmaf for s in segments]
    return VmafAggregate(
        mean_vmaf=sum(means) / len(means),
        p5_vmaf=min(p5s),
        p1_vmaf=min(p1s),
        frame_count=sum(s.frame_count for s in segments),
        segments=segments,
        backend="cpu",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
    )


def test_detect_segment_anomalies_and_constraints() -> None:
    cfg = default_config()
    agg = _aggregate([(97.0, 93.0, 92.0), (91.0, 86.0, 84.0), (95.5, 90.0, 88.0)])
    assert constraint_failures(agg, cfg)  # 整体 mean < 95
    anomalies = detect_segment_anomalies(agg, cfg, stage="verification")
    assert len(anomalies) == 1
    assert anomalies[0].segment_index == 1
    assert anomalies[0].start == 30.0
    assert "segment_mean_below_target" in anomalies[0].reason
    assert "segment_p5_below_minimum" in anomalies[0].reason
    assert anomalies[0].n_subsample == 2
    assert segment_spread(agg) == 6.0


def test_detect_anomalies_trigger_reasons_and_disclaimers() -> None:
    cfg = default_config()
    agg = _aggregate([(97.0, 94.0, 93.0), (91.0, 86.0, 84.0)])
    anomalies, reasons = detect_anomalies(
        agg, cfg, stage="verification", search_mean_vmaf=90.0
    )
    joined = " | ".join(reasons)
    assert anomalies
    assert "anomalous_segments_detected" in joined
    assert "search_verify_diff_too_large" in joined
    assert "segment_spread_too_large" in joined
    assert "verification_mean_below_target" in joined
    assert "verification_p5_below_minimum" in joined
    # 正常数据不触发
    good = _aggregate([(96.5, 92.0, 90.0), (96.0, 92.0, 90.0)])
    good_anomalies, good_reasons = detect_anomalies(
        good, cfg, stage="verification", search_mean_vmaf=96.2
    )
    assert good_anomalies == []
    assert good_reasons == []
    assert sampling_coverage_summary(100.0, 25.0, 5) == "5 segments, 25.0s sampled (25.00% of 100.0s)"


def test_detect_anomalies_synthesizes_item_for_non_segment_trigger() -> None:
    cfg = default_config()
    agg = _aggregate([(97.0, 94.0, 93.0), (96.0, 92.0, 90.0)])
    anomalies, reasons = detect_anomalies(
        agg, cfg, stage="expanded_verification", search_mean_vmaf=90.0
    )
    assert any("search_verify_diff_too_large" in r for r in reasons)
    assert len(anomalies) == 1
    item = anomalies[0]
    assert item.stage == "expanded_verification"
    assert item.segment_index == 1
    assert item.start == 30.0
    assert "search_verify_diff_too_large" in item.reason


def test_summary_and_anomaly_rows_include_required_fields(tmp_path: Path) -> None:
    cfg = default_config()
    agg = _aggregate([(97.0, 94.0, 93.0), (91.0, 86.0, 84.0)])
    anomalies, reasons = detect_anomalies(agg, cfg, stage="verification", search_mean_vmaf=90.0)
    record = TaskRecord(
        task_id="t_report",
        status=TaskStatus.COMPLETED_WITH_WARNINGS,
        input_path="/in/input.mkv",
        output_path="/out/output.mkv",
        encoder="hevc_nvenc",
        encoder_quality_param="cq",
        selected_quality=24.0,
        input_info={"duration": 100.0},
        search_result={
            "target_vmaf": 95.0,
            "p5_minimum": 90.0,
            "selected": {"sample_bytes": 1000, "vmaf": {"mean_vmaf": 90.0, "p5_vmaf": 88.0}},
        },
        verification_plan={
            "plan": {
                "segments": [
                    {"index": 0, "start": 10.0, "duration": 5.0},
                    {"index": 1, "start": 30.0, "duration": 5.0},
                ]
            }
        },
        verification_result={
            "passed": False,
            "trigger_reasons": reasons,
            "aggregate": {
                "mean_vmaf": agg.mean_vmaf,
                "p5_vmaf": agg.p5_vmaf,
                "p1_vmaf": agg.p1_vmaf,
            },
        },
        anomalies=[item.model_dump(mode="json") for item in anomalies],
    )
    summary = build_summary_row(record)
    dumped = summary.model_dump(mode="json")
    assert dumped["quality_warning"] is True
    assert dumped["quality_satisfied"] is False
    assert dumped["verification_p1_vmaf"] == agg.p1_vmaf
    assert "2 segments, 10.0s sampled (10.00% of 100.0s)" == dumped["verification_sampling_coverage"]
    rows = build_anomaly_rows(record)
    assert len(rows) == 1
    row = rows[0].model_dump(mode="json")
    required = {
        "input_path",
        "output_path",
        "encoder",
        "quality_parameter",
        "quality_value",
        "target_vmaf",
        "verification_mean_vmaf",
        "verification_p5_vmaf",
        "verification_p1_vmaf",
        "start_seconds",
        "duration_seconds",
        "reason",
        "sampling_coverage",
    }
    assert required <= set(row)
    assert row["input_path"] == "/in/input.mkv"
    assert row["stage"] == "verification"
    assert "do not represent all" in row["note"]
    # 导出 CSV：字段完整，且无异常时仍写出表头
    export_path = tmp_path / "nested" / "anomalies.csv"
    write_anomalies_export(export_path, rows)
    with open(export_path, encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == ANOMALY_CSV_FIELDS
        csv_rows = list(reader)
    assert len(csv_rows) == 1
    assert csv_rows[0]["task_id"] == "t_report"
    assert csv_rows[0]["reason"] == row["reason"]
    assert read_anomalies_csv(export_path)[0]["input_path"] == "/in/input.mkv"
    empty_path = tmp_path / "empty.csv"
    write_anomalies_export(empty_path, [])
    assert read_anomalies_csv(empty_path) == []
    assert "task_id" in empty_path.read_text(encoding="utf-8")
    # 汇总 CSV 字段包含新增的覆盖范围与扩展 P1
    for field in (
        "verification_p1_vmaf",
        "verification_sampling_coverage",
        "expanded_sampling_coverage",
        "quality_warning",
    ):
        assert field in SUMMARY_CSV_FIELDS


def test_quality_satisfied_follows_conservative_verification_policy() -> None:
    def _record(verification: dict | None, expanded: dict | None, **stats: object) -> TaskRecord:
        return TaskRecord(
            task_id="t_sat",
            status=TaskStatus.COMPLETED_WITH_WARNINGS,
            encoder="hevc_nvenc",
            verification_result=verification,
            expanded_result=expanded,
            stats=dict(stats),
        )

    # 验证失败 + 扩大抽样通过：仍不满足（不得把失败改判为通过）
    assert build_summary_row(_record({"passed": False}, {"passed": True})).quality_satisfied is False
    # 验证通过且无扩大抽样：满足
    assert build_summary_row(_record({"passed": True}, None)).quality_satisfied is True
    # 验证通过但扩大抽样失败：不满足
    assert build_summary_row(_record({"passed": True}, {"passed": False})).quality_satisfied is False
    # 降级 best-effort：即使验证通过也标记不满足
    degraded = _record({"passed": True}, None, degraded_best_effort=True)
    assert build_summary_row(degraded).quality_satisfied is False
    # 没有验证结果（如短视频跳过验证）：未知
    assert build_summary_row(_record(None, None)).quality_satisfied is None


def test_task_report_json_contains_anomalies_and_summary(tmp_path: Path) -> None:
    from avenc.core.reports import write_task_reports
    from avenc.paths import AppPaths

    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    record = TaskRecord(
        task_id="t_json",
        status=TaskStatus.COMPLETED,
        input_path="/in.mkv",
        output_path="/out.mkv",
        encoder="hevc_videotoolbox",
        encoder_quality_param="q:v",
        selected_quality=70.0,
    )
    written = write_task_reports(paths, record, ["json", "csv"])
    assert Path(written["report_path"]).exists()
    report = json.loads(Path(written["report_path"]).read_text(encoding="utf-8"))
    assert report["schema_version"]
    assert report["summary"]["task_id"] == "t_json"
    assert report["summary"]["quality_warning"] is False
    assert any("Anomaly positions" in note for note in report["notes"])
    assert Path(written["anomaly_report_path"]).exists()
    assert Path(written["summary_csv_path"]).exists()
    assert Path(written["anomalies_csv_path"]).exists()
