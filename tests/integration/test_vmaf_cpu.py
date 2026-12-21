from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from avenc.core.sampler import SampleMaterializer, plan_search_samples
from avenc.errors import EvaluatorError
from avenc.evaluators.base import VmafRequest
from avenc.evaluators.libvmaf_cpu import LibVmafCpuEvaluator
from avenc.evaluators.stats import nearest_rank_percentile
from avenc.models.encode_config import default_config
from avenc.paths import AppPaths
from avenc.services.ffmpeg import FFmpegService
from avenc.services.ffprobe import FFprobeService
from avenc.services.process_runner import ProcessRunner

pytestmark = pytest.mark.integration


def _run_ffmpeg(ffmpeg_bin: str, args: list[str]) -> None:
    cmd = [ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.fixture(scope="module")
def vmaf_pair(tmp_path_factory: pytest.TempPathFactory, ffmpeg_bin: str) -> tuple[Path, Path]:
    """2 秒 60 帧参考（FFV1 无损）与失真（压缩）视频对，均为 yuv420p 8-bit。"""
    work = tmp_path_factory.mktemp("vmaf_pair")
    ref = work / "ref.mkv"
    dist = work / "dist.mkv"
    _run_ffmpeg(
        ffmpeg_bin,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30:duration=2",
            "-an",
            "-sn",
            "-dn",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-pix_fmt",
            "yuv420p",
            str(ref),
        ],
    )
    _run_ffmpeg(
        ffmpeg_bin,
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30:duration=2",
            "-an",
            "-sn",
            "-dn",
            "-c:v",
            "mpeg4",
            "-q:v",
            "12",
            "-pix_fmt",
            "yuv420p",
            str(dist),
        ],
    )
    return ref, dist


def _evaluator(ffmpeg_bin: str, ffprobe_bin: str) -> LibVmafCpuEvaluator:
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc, executable=ffmpeg_bin)
    probe = FFprobeService(proc, executable=ffprobe_bin)
    filter_help = ffmpeg.filter_help("libvmaf")
    if filter_help is None:
        pytest.skip("当前 FFmpeg 构建不包含 CPU libvmaf 滤镜")
    evaluator = LibVmafCpuEvaluator(proc, ffmpeg, probe)
    evaluator._filter_help = filter_help  # noqa: SLF001
    return evaluator


def test_cpu_vmaf_n_subsample_1_and_2(
    vmaf_pair: tuple[Path, Path],
    tmp_path: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> None:
    ref, dist = vmaf_pair
    evaluator = _evaluator(ffmpeg_bin, ffprobe_bin)
    results = {}
    for n_subsample, expected_frames in ((2, 30), (1, 60)):
        log_path = tmp_path / f"vmaf_n{n_subsample}.json"
        result = evaluator.evaluate(
            VmafRequest(
                reference_path=str(ref),
                distorted_path=str(dist),
                log_path=str(log_path),
                model="version=vmaf_v0.6.1",
                n_subsample=n_subsample,
                threads=0,
                timeout=120,
            )
        )
        results[n_subsample] = result
        assert result.backend == "cpu"
        assert result.n_subsample == n_subsample
        assert result.frame_count == expected_frames
        assert result.decoder == "software"
        assert "setpts=PTS-STARTPTS" in result.pts_normalization
        assert log_path.exists()
        raw = json.loads(log_path.read_text(encoding="utf-8"))
        assert len(raw["frames"]) == expected_frames
        # 逐帧原始分数保留在日志中
        assert all("vmaf" in frame["metrics"] for frame in raw["frames"])
        values = [f.vmaf for f in result.frames]
        mean = sum(values) / len(values)
        assert 0.0 <= min(values) <= max(values) <= 100.0
        assert mean == pytest.approx(sum(values) / len(values))
        # libvmaf 2.x 在 n_subsample>1 时仍按全部帧汇总 pooled_metrics，
        # libvmaf 3.x 仅按参与评分帧汇总；仅在全帧评分时比较两者一致性
        if n_subsample == 1 and "mean" in result.pooled_metrics:
            assert result.pooled_metrics["mean"] == pytest.approx(mean, abs=0.05)
    # n_subsample 越大参与评分帧数越少，但平均分应接近同一质量水平
    assert results[2].frame_count < results[1].frame_count
    mean1 = sum(f.vmaf for f in results[1].frames) / len(results[1].frames)
    mean2 = sum(f.vmaf for f in results[2].frames) / len(results[2].frames)
    assert abs(mean1 - mean2) < 5.0
    assert nearest_rank_percentile([f.vmaf for f in results[1].frames], 0.05) <= mean1 + 1e-6


def test_cpu_vmaf_rejects_unsupported_pixel_format_without_conversion(
    tmp_path: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> None:
    ref = tmp_path / "ref_rgb.avi"
    dist = tmp_path / "dist_rgb.avi"
    for out in (ref, dist):
        _run_ffmpeg(
            ffmpeg_bin,
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=64x64:rate=30:duration=1",
                "-an",
                "-c:v",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                str(out),
            ],
        )
    evaluator = _evaluator(ffmpeg_bin, ffprobe_bin)
    log_path = tmp_path / "should_not_exist.json"
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.evaluate(
            VmafRequest(
                reference_path=str(ref),
                distorted_path=str(dist),
                log_path=str(log_path),
                n_subsample=1,
                timeout=60,
            )
        )
    assert excinfo.value.code == "vmaf_pixel_format_unsupported"
    # 前置校验失败，不应产生伪造的分数日志
    assert not log_path.exists()


def test_cpu_vmaf_rejects_timeline_mismatch(
    vmaf_pair: tuple[Path, Path],
    tmp_path: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> None:
    ref, _dist = vmaf_pair
    short = tmp_path / "short.mkv"
    _run_ffmpeg(
        ffmpeg_bin,
        ["-i", str(ref), "-t", "1.0", "-c:v", "ffv1", "-pix_fmt", "yuv420p", str(short)],
    )
    evaluator = _evaluator(ffmpeg_bin, ffprobe_bin)
    log_path = tmp_path / "mismatch.json"
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.evaluate(
            VmafRequest(
                reference_path=str(ref),
                distorted_path=str(short),
                log_path=str(log_path),
                n_subsample=1,
                timeout=60,
            )
        )
    assert excinfo.value.code in {"vmaf_timeline_mismatch", "vmaf_frame_count_mismatch"}
    assert not log_path.exists()


def test_sample_materializer_cache_and_determinism(
    tmp_path: Path,
    sample_video: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> None:
    config = default_config()
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc, executable=ffmpeg_bin)
    probe = FFprobeService(proc, executable=ffprobe_bin)
    info = probe.probe(sample_video)
    fingerprint = "f" * 64
    plan1 = plan_search_samples(info.duration, fingerprint, config)
    plan2 = plan_search_samples(info.duration, fingerprint, config)
    assert plan1.plan_fingerprint == plan2.plan_fingerprint
    materializer = SampleMaterializer(config, paths, proc, ffmpeg, probe)
    manifest = materializer.materialize(plan1, sample_video, info, timeout=120)
    assert manifest.source_fingerprint == fingerprint
    assert manifest.plan_fingerprint == plan1.plan_fingerprint
    assert len(manifest.segments) == len(plan1.segments)
    assert manifest.segments[0].reference_path is not None
    ref_path = Path(manifest.segments[0].reference_path)
    assert ref_path.exists() and ref_path.stat().st_size > 0
    ref_info = probe.probe(ref_path)
    assert ref_info.primary_video is not None
    assert ref_info.primary_video.pix_fmt == info.primary_video.pix_fmt
    assert ref_info.primary_video.bit_depth == info.primary_video.bit_depth
    assert manifest.segments[0].frame_count and manifest.segments[0].frame_count > 0
    assert manifest.segments[0].reference_codec in {"ffv1-lossless", "libx265-lossless"}
    manifest_file = materializer.manifest_path(plan1)
    assert manifest_file.exists()
    saved = json.loads(manifest_file.read_text(encoding="utf-8"))
    for key in ("source_fingerprint", "plan_fingerprint", "segments", "n_subsample", "created_at", "tool_version"):
        assert key in saved
    # 第二次调用命中缓存：不重新提取，文件 mtime 不变
    mtime_before = ref_path.stat().st_mtime_ns
    time.sleep(0.05)
    manifest_cached = materializer.materialize(plan1, sample_video, info, timeout=120)
    assert manifest_cached.model_dump() == manifest.model_dump()
    assert ref_path.stat().st_mtime_ns == mtime_before
    # 参考文件缺失时缓存失效并重新提取
    ref_path.unlink()
    assert materializer.load_manifest(plan1) is None
    manifest_rebuilt = materializer.materialize(plan1, sample_video, info, timeout=120)
    assert Path(manifest_rebuilt.segments[0].reference_path or "").exists()


def test_sample_materializer_rejects_truncated_cached_clip(
    tmp_path: Path,
    sample_video: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> None:
    config = default_config()
    paths = AppPaths.from_root(tmp_path / "data")
    paths.ensure()
    proc = ProcessRunner()
    ffmpeg = FFmpegService(proc, executable=ffmpeg_bin)
    probe = FFprobeService(proc, executable=ffprobe_bin)
    info = probe.probe(sample_video)
    plan = plan_search_samples(info.duration, "a" * 64, config)
    materializer = SampleMaterializer(config, paths, proc, ffmpeg, probe)
    manifest = materializer.materialize(plan, sample_video, info, timeout=120)
    ref_path = Path(manifest.segments[0].reference_path or "")
    original_frames = manifest.segments[0].frame_count or 0
    assert original_frames > 0

    # 模拟“上次中断留下的截断参考片段”：用 1 秒有效片段覆盖缓存路径并删除 manifest
    truncated = ref_path.with_name("truncated.mkv")
    result = proc.run(
        [
            ffmpeg_bin,
            "-v",
            "error",
            "-y",
            "-ss",
            "0",
            "-i",
            str(sample_video),
            "-t",
            "1",
            "-map",
            "0:v:0",
            "-c:v",
            "ffv1",
            "-an",
            str(truncated),
        ],
        timeout=60,
    )
    assert result.ok and truncated.exists()
    ref_path.unlink()
    truncated.replace(ref_path)
    materializer.manifest_path(plan).unlink()

    rebuilt = materializer.materialize(plan, sample_video, info, timeout=120)
    rebuilt_path = Path(rebuilt.segments[0].reference_path or "")
    rebuilt_info = probe.probe(rebuilt_path)
    expected_duration = plan.segments[0].duration
    assert abs(rebuilt_info.duration - expected_duration) <= 0.25
    assert (rebuilt.segments[0].frame_count or 0) == original_frames
    assert not list(ref_path.parent.glob(".*.part.mkv"))
