from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from avenc.acceleration.capability_detector import Diagnostics, run_capability_detection
from avenc.models.encode_config import default_config


def _resolve(name: str, env_key: str) -> str | None:
    override = os.environ.get(env_key)
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    return shutil.which(name)


@pytest.fixture(scope="session")
def ffmpeg_bin() -> str:
    exe = _resolve("ffmpeg", "AVENC_FFMPEG")
    if not exe:
        pytest.skip("需要真实 ffmpeg 可执行文件")
    return exe


@pytest.fixture(scope="session")
def ffprobe_bin() -> str:
    exe = _resolve("ffprobe", "AVENC_FFPROBE")
    if not exe:
        pytest.skip("需要真实 ffprobe 可执行文件")
    return exe


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str) -> Path:
    """生成 4 秒 320x240 30fps + AAC 音频的测试视频（mpeg4 原生编码器，保证可用）。"""
    out_dir = tmp_path_factory.mktemp("media")
    out = out_dir / "sample.mkv"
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
        "testsrc2=size=320x240:rate=30:duration=4",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=4",
        "-c:v",
        "mpeg4",
        "-q:v",
        "4",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        str(out),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0 or not out.exists():
        pytest.fail(f"无法生成测试视频：{result.stderr[-2000:]}")
    return out


@pytest.fixture(scope="session")
def real_diagnostics(ffmpeg_bin: str, ffprobe_bin: str) -> Diagnostics:
    return run_capability_detection(default_config())


@pytest.fixture(scope="session")
def platform_encoder(real_diagnostics: Diagnostics) -> str:
    encoders = real_diagnostics.encoders
    env = real_diagnostics.environment
    if env.is_windows and encoders["hevc_nvenc"].available:
        return "hevc_nvenc"
    if env.is_macos and encoders["hevc_videotoolbox"].available:
        return "hevc_videotoolbox"
    pytest.skip("当前环境没有可用的目标硬件编码器（需要 Windows NVIDIA 或 macOS Apple Silicon）")


@pytest.fixture(scope="session")
def platform_vmaf_backend(real_diagnostics: Diagnostics) -> str:
    evaluators = real_diagnostics.evaluators
    env = real_diagnostics.environment
    preferred = "cuda" if env.is_windows else "cpu"
    if evaluators.get(preferred) and evaluators[preferred].available:
        return preferred
    if env.is_windows and evaluators.get("cpu") and evaluators["cpu"].available:
        # 显式使用 CPU 后端（不会静默回退）
        return "cpu"
    pytest.skip("当前环境没有可用的 VMAF 评估后端")


@pytest.fixture(scope="session")
def sample_av_video(
    tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str
) -> Path:
    """12 秒 320x180 H.264 视频 + AAC 音频 + SRT 字幕 + metadata，文件名含空格与中文。"""
    out_dir = tmp_path_factory.mktemp("media_av")
    srt = out_dir / "sub.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:05,000\n测试字幕第一段\n\n"
        "2\n00:00:05,000 --> 00:00:12,000\nSecond subtitle line\n",
        encoding="utf-8",
    )
    out = out_dir / "sample 中文.mkv"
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
        "testsrc2=size=320x180:rate=30:duration=12",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:sample_rate=48000:duration=12",
        "-i",
        str(srt),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-map",
        "2:s:0",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-c:s",
        "srt",
        "-metadata",
        "title=Test 测试",
        "-shortest",
        str(out),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if result.returncode != 0 or not out.exists():
        pytest.fail(f"无法生成含音频/字幕的测试视频：{result.stderr[-2000:]}")
    return out
