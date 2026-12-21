"""Windows + NVIDIA CUDA VMAF 硬件验收测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from avenc.acceleration.capability_detector import run_capability_detection
from avenc.evaluators.base import VmafRequest
from avenc.evaluators.libvmaf_cuda import LibVmafCudaEvaluator
from avenc.models.encode_config import default_config
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.hardware


def _require_cuda_vmaf():
    diag = run_capability_detection(default_config())
    env = diag.environment
    if env.platform_type != "windows_nvidia":
        pytest.skip(f"需要 Windows + NVIDIA GPU（当前 platform_type={env.platform_type}）")
    if not env.ffmpeg_supports_libvmaf_cuda:
        pytest.skip("当前 FFmpeg 构建不包含 libvmaf_cuda 滤镜；CUDA VMAF 状态记为 not_run")
    cuda_eval = diag.evaluators["cuda"]
    assert cuda_eval.available, cuda_eval.reason
    assert cuda_eval.smoke_test is not None and cuda_eval.smoke_test.ok
    assert cuda_eval.smoke_test.details is not None
    assert cuda_eval.smoke_test.details.get("frame_count", 0) > 0
    return diag


def test_cuda_vmaf_backend() -> None:
    _require_cuda_vmaf()


def test_cuda_vmaf_ffv1_reference_uses_software_upload(tmp_path: Path) -> None:
    """真实任务使用 FFV1 无损参考样本，必须能在 NVDEC 不支持时经 hwupload_cuda 正常评估。"""
    diag = _require_cuda_vmaf()
    runner = ProcessRunner()
    ffmpeg = FFmpegService(runner)
    ffprobe = FFprobeService(runner)
    executable = ffmpeg.executable
    assert executable is not None
    ref_path = tmp_path / "ref_ffv1.mkv"
    dist_path = tmp_path / "dist_libx264.mkv"
    base = ["-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30:duration=1", "-an", "-sn", "-dn"]
    ref_cmd = [executable, *ffmpeg.build_base_args(), *base, "-c:v", "ffv1", "-pix_fmt", "yuv420p", str(ref_path)]
    dist_cmd = [
        executable,
        *ffmpeg.build_base_args(),
        *base,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "32",
        "-pix_fmt",
        "yuv420p",
        str(dist_path),
    ]
    assert runner.run(ref_cmd, timeout=120).ok
    assert runner.run(dist_cmd, timeout=120).ok

    config = default_config()
    evaluator = LibVmafCudaEvaluator(
        runner,
        ffmpeg,
        ffprobe,
        use_nvdec=config.nvidia.acceleration.nvdec,
        use_scale_cuda=config.nvidia.acceleration.scale_cuda,
        scale_npp=config.nvidia.acceleration.scale_npp,
    )
    result = evaluator.evaluate(
        VmafRequest(
            reference_path=str(ref_path),
            distorted_path=str(dist_path),
            log_path=str(tmp_path / "vmaf_ffv1_ref.json"),
            model=config.vmaf.model,
            n_subsample=1,
            timeout=180,
        )
    )
    assert result.frame_count > 0
    assert "hwupload_cuda" in result.decoder
    assert result.backend == "cuda"
    assert diag.evaluators["cuda"].available
