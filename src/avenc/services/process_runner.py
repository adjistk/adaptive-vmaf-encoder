"""统一进程执行服务。

所有 FFmpeg / FFprobe / nvidia-smi 等外部程序调用都必须经过这里：
- 以参数数组调用，禁止 shell=True 与 shell 字符串拼接
- 独立线程读取 stdout / stderr，避免管道缓冲区阻塞
- 支持超时、取消事件、进程组终止与强杀
- 结构化进度解析（FFmpeg ``-progress pipe:1``）
- 限制 stderr 日志大小并在超限时轮转
- 失败分类（encoder unavailable / CUDA init / OOM / invalid data / disk full ...）
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from avenc.errors import EXIT_FAILURE, AvencError

# FFmpeg -progress pipe:1 输出字段
_PROGRESS_KEYS = {
    "frame",
    "fps",
    "stream_0_0_q",
    "bitrate",
    "total_size",
    "out_time_us",
    "out_time_ms",
    "out_time",
    "dup_frames",
    "drop_frames",
    "speed",
    "progress",
}

_FAILURE_PATTERNS: list[tuple[str, list[str]]] = [
    ("disk_full", ["no space left on device", "disk full", "not enough space"]),
    ("permission_denied", ["permission denied", "access is denied", "operation not permitted"]),
    ("cuda_init_failed", ["cuda init failed", "cannot load libcuda", "cuda_error", "cuinit", "no capable devices"]),
    ("out_of_memory", ["out of memory", "insufficient memory", "cannot allocate memory", "memory allocation failed"]),
    ("encoder_unavailable", ["unknown encoder", "encoder not found", "encoder unavailable"]),
    ("decoder_unavailable", ["unknown decoder", "decoder not found"]),
    ("invalid_data", ["invalid data found", "error while decoding", "corrupt", "moov atom not found"]),
    ("muxer_incompatible", ["could not find tag for codec", "muxer does not support", "incorrect codec parameters"]),
    ("stream_map_failed", ["stream map", "matches no streams", "could not find input stream"]),
    ("filter_unavailable", ["no such filter", "filter not found", "failed to configure output pad"]),
]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass
class ProcessResult:
    command: list[str] = field(default_factory=list)
    returncode: int | None = None
    stdout: str = ""
    stderr_tail: str = ""
    started_at: str = ""
    ended_at: str = ""
    duration_seconds: float = 0.0
    timed_out: bool = False
    cancelled: bool = False
    stderr_log_path: str | None = None
    stdout_log_path: str | None = None
    failure_category: str | None = None
    progress_events: list[dict[str, str]] = field(default_factory=list)
    pid: int | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled


def classify_failure(stderr_text: str) -> str | None:
    lowered = stderr_text.lower()
    for category, patterns in _FAILURE_PATTERNS:
        for pattern in patterns:
            if pattern in lowered:
                return category
    return None


def _decode_line(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").rstrip("\r\n")


class _LogWriter:
    """带大小上限与单次轮转的外部日志写入器。"""

    def __init__(self, path: Path | None, *, append: bool, max_bytes: int) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.written = 0
        self.rotated = False
        self._fh: Any = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and not append:
                try:
                    path.unlink()
                except OSError:
                    pass
            self._fh = open(path, "ab")
            if append and path.exists():
                self.written = path.stat().st_size

    def write(self, raw: bytes) -> None:
        if self._fh is None:
            return
        if self.written > 0 and self.written + len(raw) > self.max_bytes and self.path is not None:
            # 达到大小上限时轮转：当前文件改名为 .1（覆盖旧备份），继续写新文件
            self.rotated = True
            try:
                self._fh.close()
            except OSError:
                pass
            backup = self.path.with_name(self.path.name + ".1")
            try:
                if backup.exists():
                    backup.unlink()
                os.replace(self.path, backup)
            except OSError:
                pass
            try:
                self._fh = open(self.path, "ab")
                self.written = 0
            except OSError:
                self._fh = None
                return
        try:
            self._fh.write(raw)
            self.written += len(raw)
        except OSError:
            self._fh = None

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


class ProcessRunner:
    """统一的外部进程执行器。"""

    def __init__(
        self,
        *,
        default_timeout: float | None = None,
        max_log_bytes: int = 32 * 1024 * 1024,
        max_capture_bytes: int = 512 * 1024,
        max_tail_bytes: int = 64 * 1024,
        terminate_grace_seconds: float = 3.0,
    ) -> None:
        self.default_timeout = default_timeout
        self.max_log_bytes = max_log_bytes
        self.max_capture_bytes = max_capture_bytes
        self.max_tail_bytes = max_tail_bytes
        self.terminate_grace_seconds = terminate_grace_seconds
        self._active_lock = threading.Lock()
        self._active: dict[int, subprocess.Popen[bytes]] = {}

    # ---- 进程终止 ----
    def _terminate_process_tree(self, proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        if os.name == "nt":
            # 使用 taskkill 终止整个进程树（ffmpeg 可能有子进程），不使用 shell
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    creationflags=creationflags,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                proc.wait(timeout=self.terminate_grace_seconds)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
            return
        killpg = getattr(os, "killpg", None)
        getpgid = getattr(os, "getpgid", None)
        sigterm = getattr(signal, "SIGTERM", 15)
        sigkill = getattr(signal, "SIGKILL", 9)
        if killpg is not None and getpgid is not None:
            try:
                killpg(getpgid(proc.pid), sigterm)
            except (OSError, ProcessLookupError):
                try:
                    proc.terminate()
                except OSError:
                    pass
        else:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=self.terminate_grace_seconds)
        except subprocess.TimeoutExpired:
            if killpg is not None and getpgid is not None:
                try:
                    killpg(getpgid(proc.pid), sigkill)
                    return
                except (OSError, ProcessLookupError):
                    pass
            try:
                proc.kill()
            except OSError:
                pass

    def terminate_active(self) -> list[int]:
        """终止当前所有活动进程（用于 Ctrl+C 优雅退出）。返回被终止的 PID 列表。"""
        with self._active_lock:
            procs = list(self._active.values())
        pids: list[int] = []
        for proc in procs:
            if proc.poll() is None:
                pids.append(proc.pid)
                self._terminate_process_tree(proc)
        return pids

    # ---- 主执行接口 ----
    def run(
        self,
        command: Sequence[str],
        *,
        timeout: float | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        stdout_log_path: Path | None = None,
        stderr_log_path: Path | None = None,
        append_logs: bool = False,
        progress_callback: Callable[[dict[str, str]], None] | None = None,
        line_callback: Callable[[str, str], None] | None = None,
        cancel_event: threading.Event | None = None,
        max_log_bytes: int | None = None,
        stdin_data: bytes | None = None,
        on_start: Callable[[int], None] | None = None,
    ) -> ProcessResult:
        """以参数数组执行进程并收集结果。"""
        args = [str(part) for part in command]
        if not args:
            raise AvencError("process_failed", "进程命令不能为空", exit_code=EXIT_FAILURE)
        effective_timeout = timeout if timeout is not None else self.default_timeout
        log_limit = max_log_bytes if max_log_bytes is not None else self.max_log_bytes

        result = ProcessResult(
            command=args,
            started_at=_utc_now(),
            stderr_log_path=str(stderr_log_path) if stderr_log_path else None,
            stdout_log_path=str(stdout_log_path) if stdout_log_path else None,
        )
        stdout_capture = bytearray()
        stderr_tail: deque[bytes] = deque()
        stderr_tail_size = 0
        stdout_lock = threading.Lock()
        stderr_lock = threading.Lock()

        stdout_writer = _LogWriter(stdout_log_path, append=append_logs, max_bytes=log_limit)
        stderr_writer = _LogWriter(stderr_log_path, append=append_logs, max_bytes=log_limit)

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd) if cwd else None,
            "env": env,
            "stdin": subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "shell": False,
            "bufsize": 0,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = creationflags
        else:
            popen_kwargs["start_new_session"] = True

        start_perf = time.monotonic()
        proc: subprocess.Popen[bytes] | None = None
        progress_state: dict[str, str] = {}

        def handle_progress(raw_line: bytes) -> None:
            line = _decode_line(raw_line)
            if "=" not in line:
                return
            key, _, value = line.partition("=")
            if key not in _PROGRESS_KEYS:
                return
            progress_state[key] = value
            if key == "progress":
                snapshot = dict(progress_state)
                result.progress_events.append(snapshot)
                progress_state.clear()
                if progress_callback is not None:
                    try:
                        progress_callback(snapshot)
                    except Exception:
                        pass

        def read_stdout() -> None:
            assert proc is not None and proc.stdout is not None
            try:
                for raw in iter(proc.stdout.readline, b""):
                    stdout_writer.write(raw)
                    with stdout_lock:
                        if len(stdout_capture) < self.max_capture_bytes:
                            remaining = self.max_capture_bytes - len(stdout_capture)
                            stdout_capture.extend(raw[:remaining])
                    if "-progress" in args or b"progress=" in raw or b"=" in raw:
                        handle_progress(raw)
                    if line_callback is not None:
                        try:
                            line_callback("stdout", _decode_line(raw))
                        except Exception:
                            pass
            except (OSError, ValueError):
                pass

        def read_stderr() -> None:
            nonlocal stderr_tail_size
            assert proc is not None and proc.stderr is not None
            try:
                for raw in iter(proc.stderr.readline, b""):
                    stderr_writer.write(raw)
                    with stderr_lock:
                        stderr_tail.append(raw)
                        stderr_tail_size += len(raw)
                        while stderr_tail_size > self.max_tail_bytes and len(stderr_tail) > 1:
                            removed = stderr_tail.popleft()
                            stderr_tail_size -= len(removed)
                    if line_callback is not None:
                        try:
                            line_callback("stderr", _decode_line(raw))
                        except Exception:
                            pass
            except (OSError, ValueError):
                pass

        try:
            try:
                proc = subprocess.Popen(args, **popen_kwargs)
            except FileNotFoundError as exc:
                result.ended_at = _utc_now()
                result.duration_seconds = time.monotonic() - start_perf
                result.returncode = None
                result.stderr_tail = str(exc)
                result.failure_category = "executable_missing"
                return result
            except OSError as exc:
                result.ended_at = _utc_now()
                result.duration_seconds = time.monotonic() - start_perf
                result.returncode = None
                result.stderr_tail = str(exc)
                result.failure_category = "spawn_failed"
                return result

            result.pid = proc.pid
            with self._active_lock:
                self._active[proc.pid] = proc
            if on_start is not None:
                try:
                    on_start(proc.pid)
                except Exception:
                    pass

            t_out = threading.Thread(target=read_stdout, name=f"stdout-{proc.pid}", daemon=True)
            t_err = threading.Thread(target=read_stderr, name=f"stderr-{proc.pid}", daemon=True)
            t_out.start()
            t_err.start()

            if stdin_data is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_data)
                    proc.stdin.close()
                except OSError:
                    pass

            deadline = (start_perf + effective_timeout) if effective_timeout and effective_timeout > 0 else None
            while True:
                # 先检查取消事件：即便进程已被 terminate_active() 提前终止，也要归类为 cancelled，
                # 避免调用方把它误判为普通 ffmpeg_failed。
                if cancel_event is not None and cancel_event.is_set():
                    result.cancelled = True
                    self._terminate_process_tree(proc)
                    result.returncode = proc.poll()
                    break
                rc = proc.poll()
                if rc is not None:
                    result.returncode = rc
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    result.timed_out = True
                    self._terminate_process_tree(proc)
                    result.returncode = proc.poll()
                    break
                time.sleep(0.03)

            t_out.join(timeout=5.0)
            t_err.join(timeout=5.0)
            result.ended_at = _utc_now()
            result.duration_seconds = time.monotonic() - start_perf
            with stdout_lock:
                result.stdout = stdout_capture.decode("utf-8", errors="replace")
            with stderr_lock:
                result.stderr_tail = b"".join(stderr_tail).decode("utf-8", errors="replace")
            if not result.ok:
                if result.timed_out:
                    result.failure_category = "timeout"
                elif result.cancelled:
                    result.failure_category = "cancelled"
                else:
                    result.failure_category = classify_failure(result.stderr_tail) or "nonzero_exit"
            return result
        except KeyboardInterrupt:
            if proc is not None:
                self._terminate_process_tree(proc)
            result.cancelled = True
            result.ended_at = _utc_now()
            result.duration_seconds = time.monotonic() - start_perf
            result.returncode = proc.poll() if proc is not None else None
            raise
        finally:
            if proc is not None:
                with self._active_lock:
                    self._active.pop(proc.pid, None)
            stdout_writer.close()
            stderr_writer.close()

    def run_ok(self, command: Sequence[str], **kwargs: Any) -> ProcessResult:
        """执行命令并在非零退出/超时/取消时抛出带分类的 AvencError。"""
        result = self.run(command, **kwargs)
        if not result.ok:
            if result.timed_out:
                raise AvencError("process_timeout", f"进程超时被终止：{result.command[0]}")
            if result.cancelled:
                raise AvencError("cancelled", f"进程被取消：{result.command[0]}")
            raise AvencError(
                "process_failed",
                f"进程退出码 {result.returncode}（分类：{result.failure_category}）",
                details={
                    "command": result.command,
                    "returncode": result.returncode,
                    "failure_category": result.failure_category,
                    "stderr_tail": result.stderr_tail[-4000:],
                    "stderr_log_path": result.stderr_log_path,
                },
            )
        return result


def parse_ffmpeg_time_us(value: str | None) -> float | None:
    """将 FFmpeg 进度中的 out_time_us 转为秒。"""
    if not value or value == "N/A":
        return None
    try:
        return int(value) / 1_000_000.0
    except ValueError:
        match = re.match(r"^(\d+):(\d+):(\d+(?:\.\d+)?)$", value)
        if match:
            h, m, s = match.groups()
            return int(h) * 3600 + int(m) * 60 + float(s)
        return None
