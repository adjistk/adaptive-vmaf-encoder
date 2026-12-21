from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from avenc.services.process_runner import ProcessRunner, classify_failure, parse_ffmpeg_time_us

PY = sys.executable


def test_process_success(tmp_path: Path) -> None:
    runner = ProcessRunner()
    result = runner.run([PY, "-c", "print('hello')"], stderr_log_path=tmp_path / "err.log")
    assert result.ok
    assert result.returncode == 0
    assert "hello" in result.stdout
    assert result.stderr_log_path == str(tmp_path / "err.log")
    assert result.duration_seconds >= 0


def test_process_nonzero_exit(tmp_path: Path) -> None:
    runner = ProcessRunner()
    err_log = tmp_path / "err.log"
    result = runner.run(
        [PY, "-c", "import sys; print('bad stuff', file=sys.stderr); sys.exit(3)"],
        stderr_log_path=err_log,
    )
    assert not result.ok
    assert result.returncode == 3
    assert "bad stuff" in result.stderr_tail
    assert "bad stuff" in err_log.read_text(encoding="utf-8")
    assert result.failure_category == "nonzero_exit"


def test_process_arguments_not_shell(tmp_path: Path) -> None:
    runner = ProcessRunner()
    # 参数中的 shell 元字符必须原样传递，而不是被 shell 解释
    tricky = "hello & echo injected | %PATH% ; 'quotes'"
    result = runner.run([PY, "-c", "import sys; print(sys.argv[1])", tricky])
    assert result.ok
    assert tricky in result.stdout


def test_process_timeout(tmp_path: Path) -> None:
    runner = ProcessRunner(terminate_grace_seconds=0.5)
    result = runner.run([PY, "-c", "import time; time.sleep(30)"], timeout=0.6)
    assert result.timed_out
    assert not result.ok
    assert result.failure_category == "timeout"
    assert result.duration_seconds < 10


def test_process_cancel_event(tmp_path: Path) -> None:
    runner = ProcessRunner(terminate_grace_seconds=0.5)
    cancel = threading.Event()

    def trigger() -> None:
        time.sleep(0.4)
        cancel.set()

    thread = threading.Thread(target=trigger)
    thread.start()
    result = runner.run([PY, "-c", "import time; time.sleep(30)"], cancel_event=cancel, timeout=20)
    thread.join()
    assert result.cancelled
    assert not result.ok
    assert result.duration_seconds < 10


def test_process_large_stdout_and_stderr_no_deadlock() -> None:
    runner = ProcessRunner(max_capture_bytes=4096, max_tail_bytes=2048)
    code = (
        "import sys\n"
        "for i in range(2000):\n"
        "    sys.stdout.write('o' * 1000 + '\\n')\n"
        "    sys.stderr.write('e' * 1000 + '\\n')\n"
        "print('DONE')\n"
    )
    result = runner.run([PY, "-c", code], timeout=60)
    assert result.ok
    assert len(result.stdout) <= 5000
    assert len(result.stderr_tail) <= 4096
    assert result.returncode == 0


def test_process_log_rotation_limits_size(tmp_path: Path) -> None:
    runner = ProcessRunner(max_log_bytes=1024)
    log = tmp_path / "out.log"
    code = "import sys\nfor i in range(500):\n    print('x' * 100, file=sys.stderr)\n"
    result = runner.run([PY, "-c", code], stderr_log_path=log, timeout=30)
    assert result.ok
    assert log.exists()
    backup = tmp_path / "out.log.1"
    assert backup.exists()
    # 轮转后当前文件与备份都受大小上限约束（允许单行略超上限）
    assert log.stat().st_size <= 1024 + 256
    assert backup.stat().st_size <= 1024 + 256
    assert backup.stat().st_size > 500


def test_process_missing_executable(tmp_path: Path) -> None:
    runner = ProcessRunner()
    result = runner.run([str(tmp_path / "no_such_program.exe")])
    assert not result.ok
    assert result.failure_category == "executable_missing"
    assert result.returncode is None


def test_progress_parsing_callback() -> None:
    runner = ProcessRunner()
    script = (
        "print('frame=10'); print('out_time_us=500000'); print('progress=continue'); "
        "print('frame=20'); print('out_time_us=1000000'); print('progress=end')"
    )
    seen: list[dict[str, str]] = []
    result = runner.run([PY, "-c", script], progress_callback=seen.append, timeout=20)
    assert result.ok
    assert len(result.progress_events) == 2
    assert seen[1]["frame"] == "20"
    assert seen[1]["progress"] == "end"


def test_parse_ffmpeg_time_us() -> None:
    assert parse_ffmpeg_time_us("1500000") == 1.5
    assert parse_ffmpeg_time_us("N/A") is None
    assert parse_ffmpeg_time_us("00:01:02.5") == pytest.approx(62.5)
    assert parse_ffmpeg_time_us(None) is None


def test_failure_classification() -> None:
    assert classify_failure("No space left on device") == "disk_full"
    assert classify_failure("CUDA init failed: no capable devices") == "cuda_init_failed"
    assert classify_failure("Unknown encoder 'foo'") == "encoder_unavailable"
    assert classify_failure("Invalid data found when processing input") == "invalid_data"
    assert classify_failure("Permission denied") == "permission_denied"
    assert classify_failure("Could not find tag for codec pcm_bluray") == "muxer_incompatible"
    assert classify_failure("something neutral") is None


def test_large_log_capture_and_stderr_file(tmp_path: Path) -> None:
    runner = ProcessRunner()
    log = tmp_path / "stderr.log"
    result = runner.run(
        [PY, "-c", "import sys; sys.stderr.write('warning line\\n'); sys.exit(0)"],
        stderr_log_path=log,
    )
    assert result.ok
    assert "warning line" in log.read_text(encoding="utf-8")
    # 退出码是主要成功判断依据：stderr 有输出不代表失败
    assert result.failure_category is None
