from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from avenc.cli.app import app
from avenc.viewer.analyze import analyze_task, build_model, load_tasks
from avenc.viewer.render import render_report_html

runner = CliRunner()


def _sample_task() -> dict[str, Any]:
    return {
        "task_id": "t_demo",
        "status": "failed",
        "phase": "expanded_verification",
        "created_at": "2026-12-21T19:42:39.874+00:00",
        "updated_at": "2026-12-21T19:42:50.074+00:00",
        "elapsed_seconds": 140.126,
        "attempts": 1,
        "input_path": "/videos/demo.mp4",
        "output_path": "/videos/demo.avenc.mp4",
        "encoder": "hevc_videotoolbox",
        "encoder_quality_param": "quality",
        "pix_fmt": "yuv420p",
        "vmaf_backend": "cpu",
        "config_snapshot": {"quality": {"target_vmaf": 95.0, "tolerance": 0.3, "p5_minimum": 90.0}},
        "input_info": {
            "duration": 600.0,
            "size": 2000,
            "container_name": "mov",
            "video_streams": [
                {
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "pix_fmt": "yuv420p10le",
                    "fps": 29.97,
                    "bit_rate": 2000000,
                }
            ],
            "audio_streams": [{}],
            "subtitle_streams": [],
        },
        "transitions": [
            {
                "from_status": "queued",
                "to_status": "probing",
                "timestamp": "2026-12-21T19:42:39.874+00:00",
                "phase": "probing",
                "reason": "probe input",
            },
            {
                "from_status": "probing",
                "to_status": "sampling",
                "timestamp": "2026-12-21T19:42:40.074+00:00",
                "phase": "sampling",
                "reason": "materialize reference samples",
            },
            {
                "from_status": "sampling",
                "to_status": "failed",
                "timestamp": "2026-12-21T19:42:50.074+00:00",
                "phase": "failed",
                "reason": "vmaf_frame_count_mismatch",
            },
        ],
        "sample_plan": {
            "plan": {
                "kind": "search",
                "n_subsample": 2,
                "segments": [{"index": 0, "start": 0.0, "duration": 5.0}, {"index": 1, "start": 100.0, "duration": 5.0}],
                "plan_fingerprint": "fp",
            },
            "manifest": {"segments": [{}, {}]},
        },
        "search_result": {
            "status": "found",
            "attempts": 2,
            "max_attempts": 8,
            "elapsed_seconds": 20.0,
            "target_vmaf": 95.0,
            "p5_minimum": 90.0,
            "bounds": {"min_value": 30, "max_value": 90},
            "selected": {
                "quality_value": 54.0,
                "sample_bytes": 1000,
                "segment_bytes": [400, 600],
                "total_duration": 10.0,
                "avg_bitrate_kbps": 1500.0,
                "passed": True,
                "fail_reasons": [],
                "vmaf": {"mean_vmaf": 95.5, "p5_vmaf": 92.0, "p1_vmaf": 88.0, "frame_count": 150},
            },
            "candidates": [
                {
                    "quality_value": 60.0,
                    "sample_bytes": 1200,
                    "avg_bitrate_kbps": 1800.0,
                    "passed": False,
                    "fail_reasons": ["mean_above_target_tolerance"],
                    "cached": True,
                    "vmaf": {"mean_vmaf": 96.9, "p5_vmaf": 93.0, "p1_vmaf": 89.0, "frame_count": 150},
                },
                {
                    "quality_value": 54.0,
                    "sample_bytes": 1000,
                    "avg_bitrate_kbps": 1500.0,
                    "passed": True,
                    "fail_reasons": [],
                    "vmaf": {"mean_vmaf": 95.5, "p5_vmaf": 92.0, "p1_vmaf": 88.0, "frame_count": 150},
                },
            ],
        },
        "selected_quality": 54.0,
        "full_encode_command": ["/usr/bin/ffmpeg", "-i", "/videos/demo.mp4", "/videos/out.mp4"],
        "output_validation": {
            "checks": {
                "codec_match": True,
                "duration_ok": False,
                "output_video_codec": "hevc",
                "failures": [{"code": "x"}],
            },
            "temp_size_bytes": 1500,
            "decode_checks": [{"position": 0.0, "timestamp_seconds": 0.0, "ok": True, "returncode": 0, "command": ["ffmpeg"]}],
        },
        "output_verified": True,
        "verification_result": {
            "stage": "verification",
            "passed": False,
            "n_subsample": 2,
            "aggregate": {
                "mean_vmaf": 94.0,
                "p5_vmaf": 89.0,
                "p1_vmaf": 85.0,
                "frame_count": 150,
                "segments": [{"index": 0, "start": 0.0, "duration": 5.0, "mean_vmaf": 94.0, "p5_vmaf": 89.0}],
            },
            "trigger_reasons": ["verification_mean_below_target: 94.0 < 95.0"],
            "search_verify_diff": 1.5,
            "anomalies": [{"segment_index": 0}],
            "notes": ["采样提示"],
            "elapsed_seconds": 10.0,
        },
        "expanded_result": None,
        "anomalies": [
            {
                "stage": "verification",
                "segment_index": 0,
                "start": 0.0,
                "duration": 5.0,
                "mean_vmaf": 94.0,
                "p5_vmaf": 89.0,
                "p1_vmaf": 85.0,
                "reason": "segment_mean_below_target (94.0 < 95.0); segment_p5_below_minimum (89.0 < 90.0)",
                "n_subsample": 2,
            }
        ],
        "error": {"code": "vmaf_frame_count_mismatch", "message": "帧数不一致", "hint": "检查片尾"},
        "warnings": ["10-bit 输入"],
    }


def test_analyze_task_derives_phases_and_metrics() -> None:
    model = analyze_task(_sample_task())
    assert model["status_key"] == "failed"
    assert model["input"]["name"] == "demo.mp4"
    assert model["input"]["size"] == 2000
    assert model["output_size"] == 1500
    assert model["compression_ratio"] == 0.75
    assert model["output_validation"]["size_bytes"] == 1500
    assert model["quality"]["target_vmaf"] == 95.0
    phases = {p["phase"]: p["duration_seconds"] for p in model["phases"]}
    assert phases["probing"] == 0.2
    assert phases["sampling"] == 10.0
    assert phases["failed"] == 0.0
    reasons = {p["phase"]: p["reason"] for p in model["phases"]}
    assert reasons["probing"] == "probe input"
    assert reasons["sampling"] == "materialize reference samples"
    assert reasons["failed"] == "vmaf_frame_count_mismatch"
    assert model["plans"]["search"]["coverage_pct"] == round(10.0 / 600.0 * 100.0, 3)
    assert model["search"]["selected_quality"] == 54.0
    assert model["target_video_codec"] == "hevc"
    assert [c["quality_value"] for c in model["search"]["candidates"]] == [54.0, 60.0]
    assert model["search"]["candidates"][0]["selected"] is True
    assert model["search"]["candidates"][1]["selected"] is False
    assert model["verification"]["passed"] is False
    assert model["verification"]["mean_vmaf"] == 94.0
    assert model["expanded"] is None
    assert model["anomalies"]["total"] == 1
    assert {g["code"] for g in model["anomalies"]["groups"]} == {
        "segment_mean_below_target",
        "segment_p5_below_minimum",
    }
    assert model["output_validation"]["checks_ok"] is False
    assert model["output_validation"]["checks"]["codec_match"] is True
    assert model["error"]["code"] == "vmaf_frame_count_mismatch"
    assert model["commands"]["full_encode"][0] == "/usr/bin/ffmpeg"


def test_analyze_task_missing_sizes_yield_none() -> None:
    raw = _sample_task()
    raw["input_info"].pop("size")
    raw["output_validation"].pop("temp_size_bytes")
    model = analyze_task(raw)
    assert model["output_size"] is None
    assert model["compression_ratio"] is None


def test_build_model_summary_and_render_escapes_data() -> None:
    raw = _sample_task()
    raw["warnings"] = ["含 </script> 的告警"]
    model = build_model([raw])
    assert model["summary"] == {
        "completed": 0,
        "completed_with_warnings": 0,
        "failed": 1,
        "other": 0,
        "total": 1,
    }
    html = render_report_html(model)
    assert "avenc 任务分析报告（1 个任务）" in html
    assert "window.__TASK_ANALYSIS__" in html
    assert "</script> 的告警" not in html
    assert "\\u003c/script\\u003e 的告警" in html
    assert "__DATA__" not in html


def test_load_tasks_skips_corrupt_json(tmp_path: Path) -> None:
    (tmp_path / "t_demo.json").write_text(json.dumps(_sample_task()), encoding="utf-8")
    (tmp_path / "t_bad.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "t_list.json").write_text("[]", encoding="utf-8")
    tasks = load_tasks(tmp_path)
    assert [t["task_id"] for t in tasks] == ["t_demo"]
    assert [t["task_id"] for t in load_tasks(tmp_path, ["t_demo", "missing"])] == ["t_demo"]


def _write_task(data_dir: Path, task_id: str = "t_demo") -> None:
    tasks_dir = data_dir / "state" / "tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    (tasks_dir / f"{task_id}.json").write_text(json.dumps(_sample_task()), encoding="utf-8")


def test_cli_report_web_generates_html(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_task(data_dir)
    out_html = tmp_path / "out" / "report.html"
    result = runner.invoke(
        app, ["--data-dir", str(data_dir), "report", "web", "-o", str(out_html), "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["task_count"] == 1
    assert payload["summary"]["failed"] == 1
    assert Path(payload["output_path"]) == out_html.resolve()
    assert payload["opened"] is False
    assert out_html.exists()
    assert "window.__TASK_ANALYSIS__" in out_html.read_text(encoding="utf-8")


def test_cli_report_web_opens_browser_by_default(tmp_path: Path, monkeypatch: Any) -> None:
    data_dir = tmp_path / "data"
    _write_task(data_dir)
    out_html = tmp_path / "report.html"
    opened_urls: list[str] = []
    monkeypatch.setattr("avenc.cli.commands.webbrowser.open", lambda url: opened_urls.append(url) or True)
    result = runner.invoke(app, ["--data-dir", str(data_dir), "report", "web", "-o", str(out_html)])
    assert result.exit_code == 0, result.output
    assert opened_urls == [out_html.resolve().as_uri()]
    assert "已在浏览器中打开" in result.output

    opened_urls.clear()
    result = runner.invoke(
        app, ["--data-dir", str(data_dir), "report", "web", "-o", str(out_html), "--no-open"]
    )
    assert result.exit_code == 0, result.output
    assert opened_urls == []


def test_cli_report_web_unknown_task_and_empty_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_task(data_dir)
    out_html = tmp_path / "report.html"
    result = runner.invoke(
        app,
        ["--data-dir", str(data_dir), "report", "web", "--task", "t_missing", "-o", str(out_html), "--json"],
    )
    assert result.exit_code == 5
    assert json.loads(result.output)["error"]["code"] == "task_not_found"
    assert not out_html.exists()

    empty_dir = tmp_path / "empty"
    result = runner.invoke(
        app, ["--data-dir", str(empty_dir), "report", "web", "-o", str(out_html), "--json"]
    )
    assert result.exit_code == 5
    assert json.loads(result.output)["error"]["code"] == "task_not_found"
