"""任务 JSON 到可视化分析模型的纯函数转换。

本模块不做任何 IO，只接收已解析的任务 JSON dict，输出可 JSON 序列化的分析模型；
所有阈值与 ``passed`` 判定均直接沿用任务 JSON 中的值，不在前端或此处重算。
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VIEWER_SCHEMA_VERSION = 1


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _status_key(status: str) -> str:
    if status in ("completed", "completed_with_warnings", "failed"):
        return status
    return "other"


def _analyze_phases(raw: dict[str, Any]) -> list[dict[str, Any]]:
    transitions = raw.get("transitions") or []
    if not isinstance(transitions, list):
        return []
    updated_at = raw.get("updated_at")
    phases: list[dict[str, Any]] = []
    for idx, tr in enumerate(transitions):
        if not isinstance(tr, dict):
            continue
        started = _parse_ts(tr.get("timestamp"))
        if idx + 1 < len(transitions) and isinstance(transitions[idx + 1], dict):
            ended = _parse_ts(transitions[idx + 1].get("timestamp"))
        else:
            ended = _parse_ts(updated_at)
        duration = round((ended - started).total_seconds(), 3) if started and ended else None
        phases.append(
            {
                "phase": str(tr.get("to_status") or ""),
                "from_status": str(tr.get("from_status") or ""),
                "started_at": tr.get("timestamp"),
                "ended_at": ended.isoformat() if ended else None,
                "duration_seconds": duration,
                "reason": str(tr.get("reason") or ""),
                "attempt": _int(tr.get("attempt")) or 0,
            }
        )
    return phases


def _analyze_quality(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = raw.get("config_snapshot") or {}
    quality = cfg.get("quality") or {}
    search = raw.get("search_result") or {}
    return {
        "target_vmaf": _float(quality.get("target_vmaf") if quality else search.get("target_vmaf")),
        "tolerance": _float(quality.get("tolerance") if quality else search.get("tolerance")),
        "p5_minimum": _float(quality.get("p5_minimum") if quality else search.get("p5_minimum")),
        "p1_minimum": _float(quality.get("p1_minimum")) if quality else None,
    }


def _analyze_input(raw: dict[str, Any]) -> dict[str, Any]:
    info = raw.get("input_info") or {}
    videos = info.get("video_streams") or []
    primary = videos[0] if videos and isinstance(videos[0], dict) else {}
    return {
        "path": raw.get("input_path"),
        "name": Path(str(raw.get("input_path") or "")).name,
        "duration": _float(info.get("duration")),
        "size": _int(info.get("size")),
        "bit_rate": _int(info.get("bit_rate")),
        "container": info.get("container_name"),
        "video_codec": primary.get("codec_name"),
        "width": _int(primary.get("width")),
        "height": _int(primary.get("height")),
        "pix_fmt": primary.get("pix_fmt"),
        "fps": _float(primary.get("fps")),
        "video_streams": len(videos),
        "audio_streams": len(info.get("audio_streams") or []),
        "subtitle_streams": len(info.get("subtitle_streams") or []),
    }


def _analyze_plan(plan_info: Any, input_duration: float | None) -> dict[str, Any] | None:
    if not isinstance(plan_info, dict):
        return None
    plan = plan_info.get("plan") or {}
    manifest = plan_info.get("manifest") or {}
    segments = plan.get("segments") or []
    sampled = sum(float(seg.get("duration") or 0.0) for seg in segments if isinstance(seg, dict))
    coverage = None
    if input_duration and input_duration > 0:
        coverage = round(sampled / input_duration * 100.0, 3)
    return {
        "kind": plan.get("kind"),
        "n_subsample": _int(plan.get("n_subsample")),
        "segment_count": len(segments),
        "sampled_seconds": round(sampled, 3),
        "coverage_pct": coverage,
        "plan_fingerprint": plan.get("plan_fingerprint"),
        "manifest_segments": len(manifest.get("segments") or []),
    }


def _analyze_candidate(cand: dict[str, Any], selected_quality: float | None) -> dict[str, Any]:
    vmaf = cand.get("vmaf") or {}
    quality = _float(cand.get("quality_value"))
    return {
        "quality_value": quality,
        "mean_vmaf": _float(vmaf.get("mean_vmaf")),
        "p5_vmaf": _float(vmaf.get("p5_vmaf")),
        "p1_vmaf": _float(vmaf.get("p1_vmaf")),
        "frame_count": _int(vmaf.get("frame_count")),
        "avg_bitrate_kbps": _float(cand.get("avg_bitrate_kbps")),
        "sample_bytes": _int(cand.get("sample_bytes")),
        "passed": bool(cand.get("passed")),
        "cached": bool(cand.get("cached")),
        "fail_reasons": [str(item) for item in (cand.get("fail_reasons") or [])],
        "elapsed_seconds": _float(cand.get("elapsed_seconds")),
        "selected": selected_quality is not None and quality == selected_quality,
    }


def _analyze_search(raw: dict[str, Any]) -> dict[str, Any] | None:
    search = raw.get("search_result")
    if not isinstance(search, dict):
        return None
    selected = search.get("selected") if isinstance(search.get("selected"), dict) else None
    selected_quality = _float(raw.get("selected_quality"))
    if selected_quality is None and selected is not None:
        selected_quality = _float(selected.get("quality_value"))
    candidates_raw = [c for c in (search.get("candidates") or []) if isinstance(c, dict)]
    candidates = sorted(
        (_analyze_candidate(c, selected_quality) for c in candidates_raw),
        key=lambda c: (c["quality_value"] is None, c["quality_value"]),
    )
    selected_vmaf = (selected or {}).get("vmaf") or {}
    selected_summary = None
    if selected is not None:
        selected_summary = {
            "quality_value": _float(selected.get("quality_value")),
            "mean_vmaf": _float(selected_vmaf.get("mean_vmaf")),
            "p5_vmaf": _float(selected_vmaf.get("p5_vmaf")),
            "p1_vmaf": _float(selected_vmaf.get("p1_vmaf")),
            "avg_bitrate_kbps": _float(selected.get("avg_bitrate_kbps")),
            "sample_bytes": _int(selected.get("sample_bytes")),
            "passed": bool(selected.get("passed")),
            "fail_reasons": [str(item) for item in (selected.get("fail_reasons") or [])],
            "elapsed_seconds": _float(selected.get("elapsed_seconds")),
        }
    return {
        "status": search.get("status"),
        "attempts": _int(search.get("attempts")),
        "max_attempts": _int(search.get("max_attempts")),
        "elapsed_seconds": _float(search.get("elapsed_seconds")),
        "target_vmaf": _float(search.get("target_vmaf")),
        "p5_minimum": _float(search.get("p5_minimum")),
        "bounds": search.get("bounds") or {},
        "selected_quality": selected_quality,
        "selected": selected_summary,
        "best_quality": search.get("best_quality") or None,
        "unstable_reason": search.get("unstable_reason"),
        "unstable_events": search.get("unstable_events") or [],
        "notes": [str(item) for item in (search.get("search_notes") or [])],
        "reference_sample_bytes": _int(raw.get("_reference_sample_bytes")),
        "candidates": candidates,
    }


def _analyze_stage_result(stage_raw: Any) -> dict[str, Any] | None:
    if not isinstance(stage_raw, dict):
        return None
    aggregate = stage_raw.get("aggregate") or {}
    segments_raw = [s for s in (aggregate.get("segments") or []) if isinstance(s, dict)]
    segments = [
        {
            "index": _int(seg.get("index")),
            "start": _float(seg.get("start")),
            "duration": _float(seg.get("duration")),
            "mean_vmaf": _float(seg.get("mean_vmaf")),
            "p5_vmaf": _float(seg.get("p5_vmaf")),
            "p1_vmaf": _float(seg.get("p1_vmaf")),
            "frame_count": _int(seg.get("frame_count")),
            "n_subsample": _int(seg.get("n_subsample")),
        }
        for seg in segments_raw
    ]
    return {
        "stage": stage_raw.get("stage"),
        "passed": bool(stage_raw.get("passed")),
        "n_subsample": _int(stage_raw.get("n_subsample")),
        "mean_vmaf": _float(aggregate.get("mean_vmaf")),
        "p5_vmaf": _float(aggregate.get("p5_vmaf")),
        "p1_vmaf": _float(aggregate.get("p1_vmaf")),
        "frame_count": _int(aggregate.get("frame_count")),
        "backend": aggregate.get("backend"),
        "model": aggregate.get("model"),
        "segments": segments,
        "trigger_reasons": [str(item) for item in (stage_raw.get("trigger_reasons") or [])],
        "search_verify_diff": _float(stage_raw.get("search_verify_diff")),
        "anomaly_count": len(stage_raw.get("anomalies") or []),
        "notes": [str(item) for item in (stage_raw.get("notes") or [])],
        "elapsed_seconds": _float(stage_raw.get("elapsed_seconds")),
    }


def _reason_codes(reason: Any) -> list[str]:
    text = str(reason or "")
    codes: list[str] = []
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        code = part.split("(", 1)[0].strip()
        codes.append(code or part)
    return codes


def _analyze_anomalies(raw: dict[str, Any]) -> dict[str, Any]:
    items_raw = [a for a in (raw.get("anomalies") or []) if isinstance(a, dict)]
    items: list[dict[str, Any]] = [
        {
            "stage": str(item.get("stage") or ""),
            "segment_index": _int(item.get("segment_index")),
            "start": _float(item.get("start")),
            "duration": _float(item.get("duration")),
            "mean_vmaf": _float(item.get("mean_vmaf")),
            "p5_vmaf": _float(item.get("p5_vmaf")),
            "p1_vmaf": _float(item.get("p1_vmaf")),
            "reason": str(item.get("reason") or ""),
            "codes": _reason_codes(item.get("reason")),
            "n_subsample": _int(item.get("n_subsample")),
        }
        for item in items_raw
    ]
    counter: Counter[tuple[str, str]] = Counter()
    for item in items:
        codes: list[str] = item["codes"] or ["unknown"]
        for code in codes:
            counter[(str(item["stage"]), code)] += 1
    groups = [
        {"stage": stage, "code": code, "count": count}
        for (stage, code), count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {"total": len(items), "groups": groups, "items": items}


def _analyze_output_validation(raw: dict[str, Any]) -> dict[str, Any] | None:
    validation = raw.get("output_validation")
    if not isinstance(validation, dict):
        return None
    checks = validation.get("checks") or {}
    bool_checks = {key: bool(value) for key, value in checks.items() if isinstance(value, bool)}
    decode_checks = [
        {
            "position": _float(item.get("position")),
            "timestamp_seconds": _float(item.get("timestamp_seconds")),
            "ok": bool(item.get("ok")),
            "returncode": _int(item.get("returncode")),
            "warnings": [str(w) for w in (item.get("warnings") or [])],
            "command": [str(x) for x in (item.get("command") or [])],
        }
        for item in (validation.get("decode_checks") or [])
        if isinstance(item, dict)
    ]
    stats = raw.get("stats") or {}
    return {
        "verified": bool(raw.get("output_verified")),
        "checks": bool_checks,
        "checks_ok": all(bool_checks.values()) if bool_checks else False,
        "failures": [str(item) for item in (checks.get("failures") or [])],
        "duration_diff_seconds": _float(checks.get("duration_diff_seconds")),
        "size_bytes": _int(validation.get("temp_size_bytes")),
        "video_codec": str(checks.get("output_video_codec") or checks.get("expected_video_codec") or "") or None,
        "decode_checks": decode_checks,
        "preflight": stats.get("encoder_preflight") or {},
        "commit": stats.get("commit") or {},
        "satisfiable": stats.get("satisfiable"),
    }


def analyze_task(raw: dict[str, Any]) -> dict[str, Any]:
    """把单个任务 JSON 转换为前端可直接消费的分析模型。"""
    status = str(raw.get("status") or "unknown")
    input_info = _analyze_input(raw)
    quality = _analyze_quality(raw)
    error = raw.get("error") if isinstance(raw.get("error"), dict) else None
    commands = raw.get("full_encode_command")
    output_validation = _analyze_output_validation(raw)
    output_size = output_validation.get("size_bytes") if output_validation else None
    compression_ratio = None
    input_size = input_info.get("size")
    if input_size and input_size > 0 and output_size is not None and output_size > 0:
        compression_ratio = round(output_size / input_size, 4)
    encoder = str(raw.get("encoder") or "")
    target_video_codec = (output_validation or {}).get("video_codec") or {
        "hevc_nvenc": "hevc",
        "hevc_videotoolbox": "hevc",
        "av1_nvenc": "av1",
    }.get(encoder)
    return {
        "task_id": str(raw.get("task_id") or ""),
        "status": status,
        "status_key": _status_key(status),
        "phase": raw.get("phase"),
        "created_at": raw.get("created_at"),
        "updated_at": raw.get("updated_at"),
        "elapsed_seconds": _float(raw.get("elapsed_seconds")),
        "attempts": _int(raw.get("attempts")) or 0,
        "completed_phases": list(raw.get("completed_phases") or []),
        "input": input_info,
        "output_path": raw.get("output_path"),
        "output_size": output_size,
        "compression_ratio": compression_ratio,
        "target_video_codec": target_video_codec,
        "encoder": encoder or None,
        "encoder_quality_param": raw.get("encoder_quality_param"),
        "pix_fmt": raw.get("pix_fmt"),
        "vmaf_backend": raw.get("vmaf_backend"),
        "options": raw.get("options") or {},
        "quality": quality,
        "error": {
            "code": str(error.get("code") or ""),
            "message": str(error.get("message") or ""),
            "hint": str(error.get("hint") or ""),
        }
        if error
        else None,
        "warnings": [str(item) for item in (raw.get("warnings") or [])],
        "phases": _analyze_phases(raw),
        "plans": {
            "search": _analyze_plan(raw.get("sample_plan"), input_info["duration"]),
            "verification": _analyze_plan(raw.get("verification_plan"), input_info["duration"]),
            "expanded": _analyze_plan(raw.get("expanded_plan"), input_info["duration"]),
        },
        "search": _analyze_search(raw),
        "verification": _analyze_stage_result(raw.get("verification_result")),
        "expanded": _analyze_stage_result(raw.get("expanded_result")),
        "anomalies": _analyze_anomalies(raw),
        "output_validation": output_validation,
        "commands": {
            "full_encode": [str(x) for x in commands] if isinstance(commands, list) else [],
        },
        "report_path": raw.get("report_path"),
        "anomaly_report_path": raw.get("anomaly_report_path"),
        "raw": raw,
    }


def summarize_tasks(tasks: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"completed": 0, "completed_with_warnings": 0, "failed": 0, "other": 0}
    for task in tasks:
        counts[task["status_key"]] = counts.get(task["status_key"], 0) + 1
    counts["total"] = len(tasks)
    return counts


def build_model(tasks_raw: list[dict[str, Any]]) -> dict[str, Any]:
    tasks = [analyze_task(raw) for raw in tasks_raw]
    return {
        "schema_version": VIEWER_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "summary": summarize_tasks(tasks),
        "tasks": tasks,
    }


def _sum_reference_sample_bytes(raw: dict[str, Any]) -> int | None:
    sample_plan = raw.get("sample_plan")
    if not isinstance(sample_plan, dict):
        return None
    manifest = sample_plan.get("manifest")
    if not isinstance(manifest, dict):
        return None
    segments = manifest.get("segments")
    if not isinstance(segments, list):
        return None
    total = 0
    found = False
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        ref_path = seg.get("reference_path")
        if not isinstance(ref_path, str) or not ref_path:
            continue
        try:
            total += Path(ref_path).stat().st_size
            found = True
        except OSError:
            continue
    return total if found else None


def load_tasks(tasks_dir: Path, task_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """读取任务 JSON 列表；损坏文件跳过并记录到 ``_load_errors`` 返回值之外的方式由调用方处理。"""
    if task_ids:
        paths = [tasks_dir / f"{task_id}.json" for task_id in task_ids]
    else:
        paths = sorted(tasks_dir.glob("*.json"), key=lambda p: p.name)
    raw_tasks: list[dict[str, Any]] = []
    for path in paths:
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict):
            payload["_reference_sample_bytes"] = _sum_reference_sample_bytes(payload)
            raw_tasks.append(payload)
    return raw_tasks
