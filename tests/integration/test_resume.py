from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from avenc.acceleration.capability_detector import Diagnostics
from avenc.cli.app import app
from avenc.core.orchestrator import EncodeOptions, TaskOrchestrator
from avenc.models.encode_config import default_config
from avenc.models.task import TaskStatus
from avenc.paths import AppPaths
from avenc.services.ffprobe import FFprobeService
from avenc.services.file_lock import FileLock, TaskAlreadyRunningError, task_lock_path
from avenc.services.output_manager import backup_output_path, temp_output_path
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.integration
runner = CliRunner()

CHILD_SCRIPT = r'''
import sys
import time
from pathlib import Path

from avenc.acceleration.capability_detector import Diagnostics
from avenc.core.orchestrator import EncodeOptions, TaskOrchestrator
from avenc.models.encode_config import default_config
from avenc.paths import AppPaths

diag_path, mode, data_root, input_path, output_dir, marker, encoder, backend = sys.argv[1:9]
diag = Diagnostics.model_validate_json(Path(diag_path).read_text(encoding="utf-8"))
paths = AppPaths.from_root(Path(data_root))
paths.ensure()
orch = TaskOrchestrator(default_config(), paths, diagnostics=diag)
marker_path = Path(marker)

def park():
    marker_path.write_text("ready", encoding="utf-8")
    time.sleep(300)

if mode == "probing":
    orig = orch._phase_probe
    def wrapped(*args, **kwargs):
        park()
        return orig(*args, **kwargs)
    orch._phase_probe = wrapped
elif mode == "sampling":
    orig = orch._phase_sampling
    def wrapped(*args, **kwargs):
        park()
        return orig(*args, **kwargs)
    orch._phase_sampling = wrapped
elif mode == "searching":
    orig = orch._phase_search
    def wrapped(*args, **kwargs):
        park()
        return orig(*args, **kwargs)
    orch._phase_search = wrapped
elif mode == "encoding":
    orig_run = orch.runner.run
    def fake_run(command, **kwargs):
        if any("partial." in str(part) for part in command):
            out = Path(command[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"incomplete-partial-output")
            park()
        return orig_run(command, **kwargs)
    orch.runner.run = fake_run
elif mode == "verifying":
    import avenc.core.orchestrator as om
    orig_verify = om.run_verification_stage
    def fake_verify(*args, **kwargs):
        park()
        return orig_verify(*args, **kwargs)
    om.run_verification_stage = fake_verify
else:
    raise SystemExit(f"unknown mode {mode}")

record = orch.encode_file(
    Path(input_path),
    EncodeOptions(encoder=encoder, vmaf_backend=backend, output_dir=Path(output_dir)),
)
marker_path.with_suffix(".done").write_text(record.status.value, encoding="utf-8")
'''

HOLDER_SCRIPT = r'''
import sys
import time
from pathlib import Path

from avenc.services.file_lock import FileLock

lock_path, marker = sys.argv[1], sys.argv[2]
lock = FileLock(Path(lock_path), timeout=5.0, metadata={"pid": 999999, "task_id": "holder"})
lock.acquire()
Path(marker).write_text("locked", encoding="utf-8")
time.sleep(300)
'''


def _make_bars(ffmpeg_bin: str, out: Path, duration: float) -> Path:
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
        f"smptebars=size=160x120:rate=15:duration={duration}",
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
def bars12(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str) -> Path:
    out_dir = tmp_path_factory.mktemp("resume12")
    return _make_bars(ffmpeg_bin, out_dir / "bars12.mkv", 12)


@pytest.fixture(scope="module")
def bars32(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str) -> Path:
    out_dir = tmp_path_factory.mktemp("resume32")
    return _make_bars(ffmpeg_bin, out_dir / "bars32.mkv", 32)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _task_state(paths: AppPaths, task_id: str) -> dict:
    return json.loads(paths.task_path(task_id).read_text(encoding="utf-8"))


def _start_and_kill_child(
    tmp_path: Path,
    paths: AppPaths,
    diagnostics: Diagnostics,
    mode: str,
    input_path: Path,
    output_dir: Path,
    encoder: str,
    backend: str,
) -> tuple[str, dict]:
    script_path = tmp_path / f"child_{mode}.py"
    script_path.write_text(CHILD_SCRIPT, encoding="utf-8")
    diag_path = tmp_path / f"diag_{mode}.json"
    diag_path.write_text(diagnostics.model_dump_json(), encoding="utf-8")
    marker = tmp_path / f"marker_{mode}.txt"
    log_path = tmp_path / f"child_{mode}.log"
    command = [
        sys.executable,
        str(script_path),
        str(diag_path),
        mode,
        str(paths.data_dir),
        str(input_path),
        str(output_dir),
        str(marker),
        encoder,
        backend,
    ]
    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(command, stdout=log_file, stderr=subprocess.STDOUT)  # noqa: SIM115
    try:
        deadline = time.monotonic() + 120
        while not marker.exists():
            if proc.poll() is not None:
                log_file.flush()
                raise AssertionError(
                    f"子进程在到达 {mode} 阶段前退出（code={proc.returncode}）：\n"
                    f"{log_path.read_text(encoding='utf-8')[-3000:]}"
                )
            if time.monotonic() > deadline:
                proc.kill()
                raise AssertionError(f"等待子进程到达 {mode} 阶段超时")
            time.sleep(0.05)
        state_files = list(paths.tasks_dir.glob("*.json"))
        assert len(state_files) == 1
        state = json.loads(state_files[0].read_text(encoding="utf-8"))
        task_id = state["task_id"]
    finally:
        proc.kill()
        proc.wait(timeout=15)
        log_file.close()
    return task_id, state


def _assert_valid_output(ffprobe_bin: str, output_path: Path) -> None:
    info = FFprobeService(ProcessRunner(), executable=ffprobe_bin).probe(output_path)
    assert info.primary_video is not None
    assert info.primary_video.codec_name in {"hevc", "av1"}
    assert info.duration > 5.0
    assert info.audio_streams


def test_resume_from_probing_via_cli_resume_all(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    output_dir = tmp_path / "out"
    task_id, before = _start_and_kill_child(
        tmp_path,
        paths,
        real_diagnostics,
        "probing",
        bars12,
        output_dir,
        platform_encoder,
        platform_vmaf_backend,
    )
    assert before["status"] == "probing"
    assert before["completed_phases"] == []
    assert before["attempts"] == 1
    assert not Path(before["output_path"]).exists()
    result = runner.invoke(
        app, ["--data-dir", str(paths.data_dir), "resume", "--all", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert payload["count"] == 1
    assert payload["tasks"][0]["task_id"] == task_id
    assert payload["tasks"][0]["status"] in ("completed", "completed_with_warnings")
    after = _task_state(paths, task_id)
    assert after["attempts"] == 2
    assert after["status"] in ("completed", "completed_with_warnings")
    assert "probed" in after["completed_phases"]
    assert "encoded" in after["completed_phases"]
    assert after["output_validation"]["checks"]["failures"] == []
    output_path = Path(after["output_path"])
    assert output_path.exists()
    _assert_valid_output(ffprobe_bin, output_path)
    events = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted(paths.events_dir.glob("*.jsonl"))
    )
    assert "task_resume" in events
    assert task_id in events


def test_resume_from_sampling(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    task_id, before = _start_and_kill_child(
        tmp_path,
        paths,
        real_diagnostics,
        "sampling",
        bars12,
        tmp_path / "out",
        platform_encoder,
        platform_vmaf_backend,
    )
    assert before["status"] == "sampling"
    assert before["completed_phases"] == ["probed"]
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    record = orchestrator.resume_task(task_id)
    assert record.status in (TaskStatus.COMPLETED, TaskStatus.COMPLETED_WITH_WARNINGS)
    assert record.attempts == 2
    assert "sampled" in record.completed_phases
    assert "searched" in record.completed_phases
    assert record.sample_plan is not None and record.sample_plan["plan"]["segments"]
    assert Path(record.output_path).exists()
    _assert_valid_output(ffprobe_bin, Path(record.output_path))


def test_resume_from_searching(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    task_id, before = _start_and_kill_child(
        tmp_path,
        paths,
        real_diagnostics,
        "searching",
        bars12,
        tmp_path / "out",
        platform_encoder,
        platform_vmaf_backend,
    )
    assert before["status"] == "searching"
    assert before["completed_phases"] == ["probed", "sampled"]
    assert before["search_result"] is None
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    record = orchestrator.resume_task(task_id)
    assert record.status in (TaskStatus.COMPLETED, TaskStatus.COMPLETED_WITH_WARNINGS)
    assert record.attempts == 2
    assert record.search_result is not None
    assert record.search_result["selected"] is not None
    assert record.selected_quality is not None
    assert "searched" in record.completed_phases
    assert Path(record.output_path).exists()
    _assert_valid_output(ffprobe_bin, Path(record.output_path))


def test_resume_from_encoding_cleans_partial_and_reuses_search(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    output_dir = tmp_path / "out"
    task_id, before = _start_and_kill_child(
        tmp_path,
        paths,
        real_diagnostics,
        "encoding",
        bars12,
        output_dir,
        platform_encoder,
        platform_vmaf_backend,
    )
    assert before["status"] == "encoding"
    assert before["completed_phases"] == ["probed", "sampled", "searched"]
    assert before["search_result"] is not None
    partial_path = Path(before["temp_output"])
    final_path = Path(before["output_path"])
    assert partial_path.exists()
    assert partial_path.read_bytes() == b"incomplete-partial-output"
    assert not final_path.exists()
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    record = orchestrator.resume_task(task_id)
    assert record.status in (TaskStatus.COMPLETED, TaskStatus.COMPLETED_WITH_WARNINGS), record.error
    assert record.attempts == 2
    # 恢复未重复搜索：搜索结果未改变
    assert record.search_result == before["search_result"]
    assert record.completed_phases.count("searched") == 1
    # 不完整临时文件没有被当作最终结果
    assert not partial_path.exists()
    assert not list(output_dir.glob("*.partial.*"))
    assert final_path.exists()
    assert final_path.read_bytes() != b"incomplete-partial-output"
    assert record.output_validation is not None
    assert record.output_validation["checks"]["failures"] == []
    assert record.stats.get("commit", {}).get("committed") is True
    _assert_valid_output(ffprobe_bin, final_path)


def test_resume_from_verifying_preserves_committed_output(
    tmp_path: Path,
    bars32: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
    ffprobe_bin: str,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    task_id, before = _start_and_kill_child(
        tmp_path,
        paths,
        real_diagnostics,
        "verifying",
        bars32,
        tmp_path / "out",
        platform_encoder,
        platform_vmaf_backend,
    )
    assert before["status"] == "verifying"
    assert "encoded" in before["completed_phases"]
    assert "verified" not in before["completed_phases"]
    assert before["verification_result"] is None
    final_path = Path(before["output_path"])
    assert final_path.exists()
    hash_before = _sha256(final_path)
    mtime_before = final_path.stat().st_mtime_ns
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    record = orchestrator.resume_task(task_id)
    assert record.status == TaskStatus.COMPLETED, record.error
    assert record.attempts == 2
    # 已验证的输出不被重新编码或覆盖
    assert final_path.exists()
    assert _sha256(final_path) == hash_before
    assert final_path.stat().st_mtime_ns == mtime_before
    assert record.verification_result is not None
    assert record.verification_result["passed"] is True
    assert "verified" in record.completed_phases
    assert "expanded_verified" in record.completed_phases
    assert record.search_result == before["search_result"]
    _assert_valid_output(ffprobe_bin, final_path)


def _pending_record(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
):
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    output_dir = tmp_path / "out"
    output_dir.mkdir(parents=True, exist_ok=True)
    record = orchestrator.build_task_record(
        bars12,
        EncodeOptions(
            encoder=platform_encoder,
            vmaf_backend=platform_vmaf_backend,
            output_dir=output_dir,
            overwrite=True,
        ),
    )
    record.status = TaskStatus.ENCODING
    record.phase = "encoding"
    record.completed_phases = ["probed", "sampled", "searched"]
    return paths, orchestrator, record


def test_recover_pending_restores_backup_between_rename_steps(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    """旧输出已改名备份、临时文件尚未替换时崩溃：恢复旧输出并清理临时文件。"""
    paths, orchestrator, record = _pending_record(
        tmp_path, bars12, real_diagnostics, platform_encoder, platform_vmaf_backend
    )
    final_path = Path(record.output_path)
    backup_path = backup_output_path(final_path, record.task_id)
    temp_path = temp_output_path(final_path, record.task_id)
    backup_path.write_bytes(b"old-good-output")
    temp_path.write_bytes(b"new-partial-output")
    assert not final_path.exists()
    record.stats["pending_commit"] = {
        "temp_path": str(temp_path),
        "final_path": str(final_path),
        "backup_path": str(backup_path),
        "overwrite": True,
        "temp_size_bytes": temp_path.stat().st_size,
    }
    orchestrator._save(record)

    orchestrator._recover_pending(record, default_config())

    assert final_path.read_bytes() == b"old-good-output"
    assert not backup_path.exists()
    assert not temp_path.exists()
    assert "pending_commit" not in record.stats
    assert "encoded" not in record.completed_phases
    assert any("覆盖备份" in warning for warning in record.warnings)
    saved = _task_state(paths, record.task_id)
    assert saved["stats"].get("pending_commit") is None
    events = "\n".join(p.read_text(encoding="utf-8") for p in sorted(paths.events_dir.glob("*.jsonl")))
    assert "recovery_backup_restored" in events


def test_recover_pending_adopts_completed_commit_and_removes_stale_backup(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    """正式文件已替换成功但状态未落盘：接管提交并清理遗留的旧输出备份。"""
    paths, orchestrator, record = _pending_record(
        tmp_path, bars12, real_diagnostics, platform_encoder, platform_vmaf_backend
    )
    final_path = Path(record.output_path)
    backup_path = backup_output_path(final_path, record.task_id)
    final_path.write_bytes(b"new-committed-output")
    backup_path.write_bytes(b"old-good-output")
    expected_codec = "av1" if record.encoder == "av1_nvenc" else "hevc"

    def _fake_probe(path: Path):
        from types import SimpleNamespace

        return SimpleNamespace(primary_video=SimpleNamespace(codec_name=expected_codec))

    orchestrator.ffprobe.probe = _fake_probe  # type: ignore[method-assign]
    record.stats["pending_commit"] = {
        "temp_path": str(temp_output_path(final_path, record.task_id)),
        "final_path": str(final_path),
        "backup_path": str(backup_path),
        "overwrite": True,
        "temp_size_bytes": final_path.stat().st_size,
    }
    orchestrator._save(record)

    orchestrator._recover_pending(record, default_config())

    assert final_path.read_bytes() == b"new-committed-output"
    assert not backup_path.exists()
    assert "encoded" in record.completed_phases
    assert record.stats.get("recovered_commit") is True
    assert "pending_commit" not in record.stats
    saved = _task_state(paths, record.task_id)
    assert saved["stats"].get("recovered_commit") is True


def test_unexpected_exception_marks_task_failed_with_report_and_log(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    """流水线内未预期异常必须落 FAILED、写报告/堆栈日志与事件，而不是停留在活跃状态。"""
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    output_dir = tmp_path / "out"
    output_dir.mkdir(parents=True, exist_ok=True)
    record = orchestrator.build_task_record(
        bars12,
        EncodeOptions(
            encoder=platform_encoder,
            vmaf_backend=platform_vmaf_backend,
            output_dir=output_dir,
            overwrite=True,
        ),
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("boom-unexpected")

    orchestrator._phase_probe = _boom  # type: ignore[method-assign]
    result = orchestrator.run_record(record)

    assert result.status == TaskStatus.FAILED
    assert result.error is not None
    assert result.error.code == "internal_error"
    assert "RuntimeError: boom-unexpected" in result.error.message
    assert result.report_path and Path(result.report_path).exists()
    report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
    assert report["task"]["status"] == "failed"
    assert report["task"]["error"]["code"] == "internal_error"
    log_file = paths.logs_dir / f"internal_error_{record.task_id}.log"
    assert log_file.exists()
    assert "RuntimeError: boom-unexpected" in log_file.read_text(encoding="utf-8")
    events = "\n".join(p.read_text(encoding="utf-8") for p in sorted(paths.events_dir.glob("*.jsonl")))
    assert "internal_error" in events
    assert "task_failed" in events
    saved = _task_state(paths, record.task_id)
    assert saved["status"] == "failed"
    assert saved["error"]["code"] == "internal_error"


def test_task_lock_rejects_concurrent_resume(
    tmp_path: Path,
    bars12: Path,
    real_diagnostics: Diagnostics,
    platform_encoder: str,
    platform_vmaf_backend: str,
) -> None:
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    orchestrator = TaskOrchestrator(default_config(), paths, diagnostics=real_diagnostics)
    record = orchestrator.build_task_record(
        bars12,
        EncodeOptions(
            encoder=platform_encoder,
            vmaf_backend=platform_vmaf_backend,
            output_dir=tmp_path / "out",
        ),
    )
    assert record.status == TaskStatus.QUEUED
    holder_script = tmp_path / "holder.py"
    holder_script.write_text(HOLDER_SCRIPT, encoding="utf-8")
    marker = tmp_path / "holder.ready"
    log_path = tmp_path / "holder.log"
    log_file = open(log_path, "w", encoding="utf-8")  # noqa: SIM115
    proc = subprocess.Popen(
        [
            sys.executable,
            str(holder_script),
            str(task_lock_path(paths.locks_dir, record.task_id)),
            str(marker),
        ],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    try:
        deadline = time.monotonic() + 60
        while not marker.exists():
            if proc.poll() is not None:
                log_file.flush()
                raise AssertionError(log_path.read_text(encoding="utf-8")[-2000:])
            if time.monotonic() > deadline:
                raise AssertionError("锁持有进程启动超时")
            time.sleep(0.05)
        state_before = _task_state(paths, record.task_id)
        with pytest.raises(TaskAlreadyRunningError) as excinfo:
            orchestrator.resume_task(record.task_id)
        assert excinfo.value.code == "task_already_running"
        assert excinfo.value.details.get("task_id") == record.task_id
        state_after = _task_state(paths, record.task_id)
        assert state_after["status"] == state_before["status"]
        assert state_after["attempts"] == state_before["attempts"]
    finally:
        proc.kill()
        proc.wait(timeout=15)
        log_file.close()
    # 持锁进程退出后 OS 自动释放锁，可再次获取
    lock = FileLock(task_lock_path(paths.locks_dir, record.task_id), timeout=3.0)
    lock.acquire()
    lock.release()
