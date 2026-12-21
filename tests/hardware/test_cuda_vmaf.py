"""Windows + NVIDIA CUDA VMAF 硬件验收测试。"""

from __future__ import annotations

import pytest

from avenc.acceleration.capability_detector import run_capability_detection
from avenc.models.encode_config import default_config

pytestmark = pytest.mark.hardware


def test_cuda_vmaf_backend() -> None:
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
