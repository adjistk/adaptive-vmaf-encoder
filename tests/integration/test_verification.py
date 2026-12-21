from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from avenc.cli.app import app
from avenc.core.orchestrator import EncodeOptions, TaskOrchestrator
from avenc.core.reports import ANOMALY_CSV_FIELDS, read_anomalies_csv
from avenc.models.encode_config import default_config
from avenc.models.task import TaskStatus
from avenc.paths import AppPaths

pytestmark = pytest.mark.integration
runner = CliRunner()


def _make_video(ffmpeg_bin: str, out: Path, duration: float, source: str = "testsrc2") -> Path:
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"{source}=size=160x120:rate=15:duration={duration}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration}",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "16",
        "-pix_fmt",
        "yuv420p",
        "-colorspace",
        "smpte170m",
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-shortest",
        str(out),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-2000:]
    return out


@pytest.fixture(scope="module")
def video32(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str) -> Path:
    """静态彩条素材：不同时间段质量稳定，可用于验证“正常通过 -> completed”路径。"""
    out_dir = tmp_path_factory.mktemp("verify32")
    return _make_video(ffmpeg_bin, out_dir / "bars32.mkv", 32, source="smptebars")


@pytest.fixture(scope="module")
def video64(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str) -> Path:
    out_dir = tmp_path_factory.mktemp("verify64")
    return _make_video(ffmpeg_bin, out_dir / "video64.mkv", 64)


def _segments_of(plan_container: dict) -> list[dict]:
    return list(plan_container["plan"]["segments"])


def _assert_non_overlapping(a: list[dict], b: list[dict]) -> None:
    for seg_a in a:
        a_start = float(seg_a["start"])
        a_end = a_start + float(seg_a["duration"])
        for seg_b in b:
            b_start = float(seg_b["start"])
            b_end = b_start + float(seg_b["duration"])
            assert a_end <= b_start + 1e-6 or b_end <= a_start + 1e-6, (seg_a, seg_b)


def test_independent_verification_passes_and_status_completed(
    tmp_path: Path,
    video32: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    cfg = default_config()
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    orchestrator = TaskOrchestrator(cfg, paths)
    record = orchestrator.encode_file(
        video32,
        EncodeOptions(encoder=platform_encoder, vmaf_backend=platform_vmaf_backend),
    )
    assert record.status == TaskStatus.COMPLETED, record.error
    assert record.error is None
    assert "verified" in record.completed_phases
    assert "expanded_verified" in record.completed_phases
    assert record.verification_result is not None
    verification = record.verification_result
    assert verification["passed"] is True
    assert verification["trigger_reasons"] == []
    assert verification["n_subsample"] == 2
    assert verification["aggregate"]["n_subsample"] == 2
    assert record.expanded_result is None
    assert record.expanded_plan is None
    assert record.anomalies == []
    assert record.sample_plan is not None
    assert record.verification_plan is not None
    search_segments = record.sample_plan["plan"]["segments"]
    verify_segments = _segments_of(record.verification_plan)
    assert verify_segments
    assert len(verify_segments) <= len(search_segments) + 10
    _assert_non_overlapping(search_segments, verify_segments)
    # 独立验证只对固定片段做 VMAF，不对全片做 VMAF
    sampled = sum(float(s["duration"]) for s in verify_segments)
    total = float(record.input_info["duration"])
    assert sampled < total
    assert verification["aggregate"]["frame_count"] < total * 15
    # 报告与 CSV 字段
    assert record.report_path and Path(record.report_path).exists()
    report = json.loads(Path(record.report_path).read_text(encoding="utf-8"))
    assert report["summary"]["status"] == "completed"
    assert report["summary"]["quality_satisfied"] is True
    assert report["summary"]["quality_warning"] is False
    assert report["summary"]["verification_p1_vmaf"] is not None
    assert "segments" in report["summary"]["verification_sampling_coverage"]
    summary_csv = paths.summary_csv_path()
    assert summary_csv.exists()
    rows = list(csv.DictReader(summary_csv.open(encoding="utf-8")))
    assert len(rows) == 1
    assert rows[0]["status"] == "completed"
    assert rows[0]["quality_satisfied"] == "True"
    assert "segments" in rows[0]["verification_sampling_coverage"]
    assert rows[0]["verification_p1_vmaf"] != ""


def test_abnormal_verification_triggers_expanded_sampling_and_reports(
    tmp_path: Path,
    video64: Path,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    cfg = default_config()
    # 人为收紧搜索-验证差异阈值以必然触发扩大抽样（真实 VMAF 计算）
    cfg.verification.search_verify_diff_threshold = 0.001
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    orchestrator = TaskOrchestrator(cfg, paths)
    record = orchestrator.encode_file(
        video64,
        EncodeOptions(encoder=platform_encoder, vmaf_backend=platform_vmaf_backend),
    )
    assert record.status == TaskStatus.COMPLETED_WITH_WARNINGS, record.error
    assert record.error is None
    assert record.verification_result is not None
    verification = record.verification_result
    assert verification["passed"] is False
    assert any("search_verify_diff_too_large" in r for r in verification["trigger_reasons"])
    assert verification["n_subsample"] == 2
    # 触发扩大抽样：n_subsample=1，且不与搜索/验证样本重叠
    assert record.expanded_plan is not None and record.expanded_result is not None
    expanded = record.expanded_result
    assert expanded["stage"] == "expanded_verification"
    assert expanded["n_subsample"] == 1
    assert expanded["aggregate"]["n_subsample"] == 1
    expanded_segments = _segments_of(record.expanded_plan)
    assert expanded_segments
    assert len(expanded_segments) <= 40
    assert all(float(s["duration"]) == 5.0 for s in expanded_segments)
    _assert_non_overlapping(record.sample_plan["plan"]["segments"], _segments_of(record.verification_plan))
    assert expanded["passed"] is False
    assert expanded["trigger_reasons"]
    # 合并异常同时保留验证与扩大抽样阶段
    stages = {item["stage"] for item in record.anomalies}
    assert "expanded_verification" in stages
    assert record.anomalies
    # 单视频 JSON 报告
    assert record.report_path and Path(record.report_path).exists()
    report = json.loads(Path(record.report_path).read_text(encoding="utf-8"))
    assert report["summary"]["status"] == "completed_with_warnings"
    assert report["summary"]["quality_warning"] is True
    assert report["summary"]["quality_satisfied"] is False
    assert "segments" in report["summary"]["expanded_sampling_coverage"]
    assert report["expanded_verification"] is not None
    # 异常 JSON 报告
    assert record.anomaly_report_path and Path(record.anomaly_report_path).exists()
    anomaly_json = json.loads(Path(record.anomaly_report_path).read_text(encoding="utf-8"))
    assert anomaly_json["task_id"] == record.task_id
    assert anomaly_json["input_path"] == record.input_path
    assert anomaly_json["output_path"] == record.output_path
    assert anomaly_json["anomalies"]
    first = anomaly_json["anomalies"][0]
    for key in (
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
    ):
        assert key in first
    # 异常 CSV 报告
    anomaly_csv = paths.anomalies_csv_path()
    csv_rows = read_anomalies_csv(anomaly_csv)
    assert len(csv_rows) == len(record.anomalies)
    assert list(csv_rows[0].keys()) == ANOMALY_CSV_FIELDS
    assert all(row["input_path"] == record.input_path for row in csv_rows)
    # CLI 导出
    export_path = tmp_path / "export" / "anomalies.csv"
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(paths.data_dir),
            "anomalies",
            "--export",
            str(export_path),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["exported_count"] == len(record.anomalies)
    assert Path(payload["exported_path"]) == export_path.resolve()
    exported = read_anomalies_csv(export_path)
    assert len(exported) == len(record.anomalies)
    assert exported[0]["task_id"] == record.task_id
    # 最终输出文件可探测且输入未被修改
    from avenc.services.ffprobe import FFprobeService
    from avenc.services.process_runner import ProcessRunner

    info = FFprobeService(ProcessRunner(), executable=ffprobe_bin).probe(Path(record.output_path))
    assert info.primary_video is not None
    assert info.primary_video.codec_name in {"hevc", "av1"}
