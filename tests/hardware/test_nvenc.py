"""Windows + NVIDIA 硬件验收测试（真实 NVENC 短片段 smoke test）。

在没有真实 NVIDIA GPU 的环境下跳过，并在跳过原因中明确说明，不伪称通过。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from avenc.acceleration.capability_detector import run_capability_detection
from avenc.core.orchestrator import EncodeOptions, TaskOrchestrator
from avenc.encoders.base import encode_adapter_factory
from avenc.errors import AvencError
from avenc.models.encode_config import EncodeConfig, default_config
from avenc.paths import AppPaths
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.hardware


def test_windows_nvidia_nvenc_capabilities() -> None:
    diag = run_capability_detection(default_config())
    env = diag.environment
    if env.platform_type != "windows_nvidia":
        pytest.skip(f"需要 Windows + NVIDIA GPU（当前 platform_type={env.platform_type}）")
    assert env.gpus, "Windows NVIDIA 平台必须检测到真实 GPU"
    assert env.primary_gpu is not None and env.primary_gpu.name

    cuda = diag.cuda
    assert cuda is not None
    assert cuda.nvidia_gpu_detected
    assert cuda.cuda_hwaccel
    assert cuda.nvdec_available

    for name in ("hevc_nvenc", "av1_nvenc"):
        caps = diag.encoders[name]
        if name not in env.ffmpeg_encoders:
            assert not caps.available
            assert caps.code and caps.reason
            continue
        # FFmpeg 暴露该编码器时必须执行真实短片段 smoke test
        assert caps.smoke_test is not None, f"{name} 未执行 smoke test"
        assert caps.available == caps.smoke_test.ok
        if caps.available:
            assert caps.smoke_test.ok
            assert (caps.smoke_test.details or {}).get("output_bytes", 0) > 0
        else:
            assert caps.code and caps.reason

    # 至少 HEVC NVENC 必须在支持 NVENC 的 Windows NVIDIA 机器上可用
    assert diag.encoders["hevc_nvenc"].available, diag.encoders["hevc_nvenc"].reason


def test_nvenc_adapters_generate_valid_outputs(tmp_path: Path) -> None:
    """使用真实适配器参数生成 HEVC NVENC / AV1 NVENC 文件，并复核输出 codec。"""
    config = default_config()
    diag = run_capability_detection(config)
    env = diag.environment
    if env.platform_type != "windows_nvidia":
        pytest.skip(f"需要 Windows + NVIDIA GPU（当前 platform_type={env.platform_type}）")
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc)
    probe = FFprobeService(proc)
    for name, codec in (("hevc_nvenc", "hevc"), ("av1_nvenc", "av1")):
        caps = diag.encoders[name]
        if not caps.available:
            # 例如硬件不支持 AV1 NVENC 时必须明确不可用并给出原因
            assert caps.code and caps.reason
            continue
        adapter = encode_adapter_factory(name, config, ffmpeg)
        adapter._help = ffmpeg.encoder_help(name)  # noqa: SLF001
        encode_cfg = EncodeConfig(
            encoder=name,
            pix_fmt="yuv420p",
            source_pix_fmt="yuv420p",
            bit_depth=8,
            output_extension="mkv",
            container_format="matroska",
            video_only=True,
        )
        video_args = adapter.build_video_args(encode_cfg, adapter.initial_quality())
        output = tmp_path / f"{name}.mkv"
        command = [
            ffmpeg.executable or "ffmpeg",
            *ffmpeg.build_base_args(),
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30:duration=2",
            "-an",
            "-sn",
            "-dn",
            *video_args,
            "-frames:v",
            "60",
            str(output),
        ]
        result = proc.run(command, timeout=120)
        assert result.ok, result.stderr_tail[-2000:]
        info = probe.probe(output)
        assert info.primary_video is not None
        assert info.primary_video.codec_name == codec
        assert (info.primary_video.width, info.primary_video.height) == (320, 240)
        assert info.primary_video.pix_fmt == "yuv420p"


def test_gpu_device_lock_serializes_tasks(tmp_path: Path) -> None:
    config = default_config()
    diag = run_capability_detection(config)
    env = diag.environment
    if env.platform_type != "windows_nvidia":
        pytest.skip(f"需要 Windows + NVIDIA GPU（当前 platform_type={env.platform_type}）")
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    dummy = tmp_path / "dummy.mkv"
    dummy.write_bytes(b"dummy")
    orch1 = TaskOrchestrator(config, paths, diagnostics=diag)
    orch2 = TaskOrchestrator(config, paths, diagnostics=diag)
    rec1 = orch1.build_task_record(
        dummy, EncodeOptions(encoder="hevc_nvenc", output_dir=tmp_path / "out1")
    )
    rec2 = orch2.build_task_record(
        dummy, EncodeOptions(encoder="hevc_nvenc", output_dir=tmp_path / "out2")
    )
    lock1 = orch1._acquire_gpu_slot(rec1)  # noqa: SLF001
    assert lock1 is not None
    state: dict[str, object] = {}

    def worker() -> None:
        try:
            state["lock"] = orch2._acquire_gpu_slot(rec2)  # noqa: SLF001
            state["ok"] = True
        except AvencError as exc:
            state["error"] = exc.code

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.5)
    # 单卡默认 1 个槽位：第二个任务必须被阻塞，不能同时进入 GPU 编码
    assert "ok" not in state
    lock1.release()
    thread.join(timeout=10)
    assert state.get("ok") is True
    lock2 = state.get("lock")
    assert lock2 is not None
    lock2.release()  # type: ignore[union-attr]
    # 等待中被取消时明确抛出 interrupted，而不是继续运行
    lock3 = orch1._acquire_gpu_slot(rec1)  # noqa: SLF001
    assert lock3 is not None
    orch2.cancel_event.set()
    with pytest.raises(AvencError) as excinfo:
        orch2._acquire_gpu_slot(rec2)  # noqa: SLF001
    assert excinfo.value.code == "interrupted"
    lock3.release()
