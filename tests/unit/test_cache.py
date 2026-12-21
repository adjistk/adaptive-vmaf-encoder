from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from avenc.core.cache import (
    REQUIRED_CONTEXT_KEYS,
    CandidateCache,
    build_cache_context,
    cache_key_from_context,
    resolve_vmaf_model_file_hash,
)
from avenc.core.quality_evaluator import CandidateEvaluator
from avenc.core.sampler import plan_search_samples
from avenc.encoders.hevc_nvenc import HevcNvencAdapter
from avenc.errors import AvencError, EvaluatorError
from avenc.evaluators.base import VmafRequest
from avenc.models.encode_config import default_config
from avenc.models.media_info import MediaInfo, VideoStream
from avenc.models.quality_result import CandidateResult, FrameScore, VmafAggregate, VmafResult
from avenc.models.sampling import CachedSample, SampleManifest
from avenc.paths import AppPaths
from avenc.services.ffmpeg import FFmpegService
from avenc.services.process_runner import ProcessResult


def _context(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "input_sha256": "a" * 64,
        "encoder": "hevc_nvenc",
        "quality_value": 24.0,
        "ffmpeg_version": "8.1.2",
        "ffmpeg_configuration_digest": "cfg",
        "gpu_model": "RTX 4070",
        "gpu_driver": "621.47",
        "platform_type": "windows_nvidia",
        "encoder_args_digest": "enc-args",
        "vmaf_model": "version=vmaf_v0.6.1",
        "vmaf_model_file_hash": None,
        "vmaf_backend": "cpu",
        "vmaf_filter_digest": "filter",
        "sample_plan_fingerprint": "b" * 64,
        "sampling_preprocess": {"n_subsample": 2, "segment_duration": 5.0},
        "pixel_format": "yuv420p",
        "color_config": {"color_space": "bt709"},
    }
    base.update(overrides)
    return build_cache_context(**base)


def _candidate(plan_fp: str) -> CandidateResult:
    return CandidateResult(
        quality_value=24.0,
        sample_bytes=123456,
        segment_bytes=[123456],
        total_duration=25.0,
        avg_bitrate_kbps=40.0,
        vmaf=VmafAggregate(
            mean_vmaf=95.5,
            p5_vmaf=92.0,
            p1_vmaf=90.0,
            frame_count=150,
            backend="cpu",
            model="version=vmaf_v0.6.1",
            n_subsample=2,
        ),
        passed=True,
        sample_plan_fingerprint=plan_fp,
    )


def test_cache_context_has_all_required_keys() -> None:
    ctx = _context()
    assert set(REQUIRED_CONTEXT_KEYS) <= set(ctx)
    assert ctx["avenc_version"]
    assert ctx["cache_schema_version"] == 1
    key = cache_key_from_context(ctx)
    assert len(key) == 64
    assert key == cache_key_from_context(_context())


def test_cache_key_changes_on_every_dimension() -> None:
    base_key = cache_key_from_context(_context())
    changes: list[dict[str, Any]] = [
        {"input_sha256": "c" * 64},
        {"encoder": "av1_nvenc"},
        {"quality_value": 25.0},
        {"ffmpeg_version": "9.0"},
        {"ffmpeg_configuration_digest": "cfg2"},
        {"gpu_model": "RTX 5090"},
        {"gpu_driver": "700.00"},
        {"platform_type": "macos_apple_silicon"},
        {"encoder_args_digest": "enc-args2"},
        {"vmaf_model": "version=vmaf_v0.6.1-custom"},
        {"vmaf_model_file_hash": "d" * 64},
        {"vmaf_backend": "cuda"},
        {"vmaf_filter_digest": "filter2"},
        {"sample_plan_fingerprint": "e" * 64},
        {"sampling_preprocess": {"n_subsample": 1, "segment_duration": 5.0}},
        {"pixel_format": "p010le"},
        {"color_config": {"color_space": "bt2020nc"}},
    ]
    for change in changes:
        assert cache_key_from_context(_context(**change)) != base_key, change


def test_cache_context_missing_key_raises() -> None:
    ctx = _context()
    del ctx["encoder_args_digest"]
    with pytest.raises(AvencError) as excinfo:
        cache_key_from_context(ctx)
    assert excinfo.value.code == "cache_invalid"


def test_vmaf_model_file_hash(tmp_path: Path) -> None:
    assert resolve_vmaf_model_file_hash("version=vmaf_v0.6.1") is None
    model_file = tmp_path / "model.json"
    model_file.write_text('{"model": "test"}', encoding="utf-8")
    hash1 = resolve_vmaf_model_file_hash(str(model_file))
    assert hash1 is not None and len(hash1) == 64
    hash2 = resolve_vmaf_model_file_hash(f"path={model_file}")
    assert hash2 == hash1
    model_file.write_text('{"model": "changed"}', encoding="utf-8")
    assert resolve_vmaf_model_file_hash(str(model_file)) != hash1


def test_cache_store_and_load_roundtrip(app_paths) -> None:
    cache = CandidateCache(app_paths)
    ctx = _context()
    key = cache_key_from_context(ctx)
    assert cache.load(key, ctx) is None
    candidate = _candidate(ctx["sample_plan_fingerprint"])
    path = cache.store(key, ctx, candidate)
    assert path.exists()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["schema_version"] == 1
    assert stored["cache_key"] == key
    assert stored["context"] == ctx
    assert stored["created_at"]
    assert stored["candidate"]["sample_bytes"] == 123456
    loaded = cache.load(key, ctx)
    assert loaded is not None
    assert loaded.cached is True
    assert loaded.quality_value == 24.0
    assert loaded.vmaf.mean_vmaf == 95.5
    assert loaded.sample_plan_fingerprint == ctx["sample_plan_fingerprint"]
    # 任何关键上下文变化 -> 失效
    for change in ({"gpu_driver": "700.00"}, {"vmaf_backend": "cuda"}, {"input_sha256": "c" * 64}):
        changed = _context(**change)
        assert cache.load(cache_key_from_context(changed), changed) is None


def test_cache_invalid_files_are_ignored(app_paths) -> None:
    cache = CandidateCache(app_paths)
    ctx = _context()
    key = cache_key_from_context(ctx)
    path = cache.store(key, ctx, _candidate(ctx["sample_plan_fingerprint"]))
    original = json.loads(path.read_text(encoding="utf-8"))

    def write(data: Any) -> None:
        path.write_text(json.dumps(data), encoding="utf-8")

    # schema 不匹配
    bad = dict(original)
    bad["schema_version"] = 99
    write(bad)
    assert cache.load(key, ctx) is None
    # cache_key 不匹配
    bad = dict(original)
    bad["cache_key"] = "0" * 64
    write(bad)
    assert cache.load(key, ctx) is None
    # 候选缺少 sample_plan_fingerprint 不一致
    bad = json.loads(json.dumps(original))
    bad["candidate"]["sample_plan_fingerprint"] = "f" * 64
    write(bad)
    assert cache.load(key, ctx) is None
    # 上下文篡改
    bad = json.loads(json.dumps(original))
    bad["context"]["vmaf_backend"] = "cuda"
    write(bad)
    assert cache.load(key, ctx) is None
    # 损坏 JSON
    path.write_text("{not json", encoding="utf-8")
    assert cache.load(key, ctx) is None
    # 非法 candidate 结构
    write({"schema_version": 1, "cache_key": key, "context": ctx, "candidate": {"bad": 1}})
    assert cache.load(key, ctx) is None


class _FakeRunner:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    def run(self, command: list[str], **kwargs: Any) -> ProcessResult:
        self.calls.append(list(command))
        if self.fail:
            return ProcessResult(command=list(command), returncode=1, stderr_tail="boom", failure_category="nonzero_error")
        out = Path(command[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-encoded-segment")
        return ProcessResult(command=list(command), returncode=0)


class _FakeEvaluator:
    backend = "cpu"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def evaluate(self, request: VmafRequest) -> VmafResult:
        self.calls += 1
        if self.fail:
            raise EvaluatorError("vmaf_failed", "synthetic failure")
        return VmafResult(
            backend="cpu",
            model=request.model,
            n_subsample=request.n_subsample,
            reference_path=request.reference_path,
            distorted_path=request.distorted_path,
            frames=[FrameScore(frame_num=0, vmaf=96.0), FrameScore(frame_num=2, vmaf=95.0)],
            log_path=request.log_path,
        )


def _evaluator(
    app_paths,
    tmp_path: Path,
    *,
    runner: _FakeRunner,
    evaluator: _FakeEvaluator,
    config=None,
) -> tuple[CandidateEvaluator, dict[str, Any]]:
    cfg = config or default_config()
    tmp_path.mkdir(parents=True, exist_ok=True)
    plan = plan_search_samples(12.0, "a" * 64, cfg)
    ref = tmp_path / "ref_0.mkv"
    ref.write_bytes(b"ref")
    manifest = SampleManifest(
        source_fingerprint=plan.source_fingerprint,
        plan_fingerprint=plan.plan_fingerprint,
        kind=plan.kind,
        segment_duration=plan.segment_duration,
        n_subsample=plan.n_subsample,
        segments=[
            CachedSample(index=s.index, start=s.start, duration=s.duration, frame_count=150, reference_path=str(ref))
            for s in plan.segments
        ],
        created_at="2026-01-01T00:00:00+00:00",
        tool_version="test",
    )
    input_path = tmp_path / "input.mkv"
    input_path.write_bytes(b"input")
    info = MediaInfo(
        path=str(input_path),
        duration=12.0,
        video_streams=[
            VideoStream(
                index=0,
                codec_name="h264",
                width=320,
                height=180,
                pix_fmt="yuv420p",
                bit_depth=8,
                fps=30.0,
                duration=12.0,
                nb_frames=360,
                color_space="bt709",
            )
        ],
    )
    adapter = HevcNvencAdapter(cfg)
    ffmpeg = FFmpegService(runner, executable="fake-ffmpeg")  # type: ignore[arg-type]
    evaluator_obj = CandidateEvaluator(  # noqa: F841
        config=cfg,
        paths=app_paths,
        runner=runner,  # type: ignore[arg-type]
        ffmpeg=ffmpeg,
        ffprobe=SimpleNamespace(probe=lambda _path: info),
        adapter=adapter,
        evaluator=evaluator,
        task_id="t_test",
        plan=plan,
        manifest=manifest,
        input_path=input_path,
        input_info=info,
        pix_fmt="yuv420p",
        input_sha256="a" * 64,
        ffmpeg_version="8.1.2",
        ffmpeg_configuration_digest="cfg",
        gpu_model="RTX 4070",
        gpu_driver="621.47",
        platform_type="windows_nvidia",
        vmaf_filter_digest="filter",
    )
    return evaluator_obj, {}


def test_candidate_evaluator_caches_complete_candidate_and_reuses_it(app_paths, tmp_path: Path) -> None:
    runner = _FakeRunner()
    vmaf = _FakeEvaluator()
    evaluator, _ = _evaluator(app_paths, tmp_path, runner=runner, evaluator=vmaf)
    first = evaluator.evaluate(24)
    assert first.cached is False
    assert first.passed is True
    assert first.sample_plan_fingerprint == evaluator.plan.plan_fingerprint
    assert len(runner.calls) == 1 and vmaf.calls == 1
    cache_files = list(app_paths.cache_dir.glob("*.json"))
    assert len(cache_files) == 1
    encoded = cache_files[0].read_text(encoding="utf-8")
    assert "sample_plan_fingerprint" in encoded
    second = evaluator.evaluate(24)
    assert second.cached is True
    assert second.sample_bytes == first.sample_bytes
    assert second.vmaf.mean_vmaf == first.vmaf.mean_vmaf
    # 命中缓存后不再重复编码或重复运行 VMAF
    assert len(runner.calls) == 1 and vmaf.calls == 1


def test_candidate_evaluator_does_not_cache_incomplete_or_failed_candidates(app_paths, tmp_path: Path) -> None:
    # VMAF 中途失败：不能写入缓存
    runner = _FakeRunner()
    failing_vmaf = _FakeEvaluator(fail=True)
    evaluator, _ = _evaluator(app_paths, tmp_path / "case1", runner=runner, evaluator=failing_vmaf)
    with pytest.raises(EvaluatorError):
        evaluator.evaluate(24)
    assert list(app_paths.cache_dir.glob("*.json")) == []
    # 编码失败：同样不能写入缓存
    failing_runner = _FakeRunner(fail=True)
    vmaf2 = _FakeEvaluator()
    evaluator2, _ = _evaluator(app_paths, tmp_path / "case2", runner=failing_runner, evaluator=vmaf2)
    with pytest.raises(AvencError) as excinfo:
        evaluator2.evaluate(24)
    assert excinfo.value.code == "ffmpeg_failed"
    assert list(app_paths.cache_dir.glob("*.json")) == []
    assert vmaf2.calls == 0


def test_candidate_evaluator_recomputes_constraints_on_cache_hit(app_paths, tmp_path: Path) -> None:
    runner = _FakeRunner()
    vmaf = _FakeEvaluator()
    config = default_config()
    evaluator, _ = _evaluator(app_paths, tmp_path, runner=runner, evaluator=vmaf, config=config)
    first = evaluator.evaluate(24)
    assert first.cached is False
    assert first.passed is True
    assert len(runner.calls) == 1 and vmaf.calls == 1

    # 同一缓存键下提高目标：仍复用缓存（不重新编码），但 passed 必须按新约束重算
    config.quality.target_vmaf = 99.0
    stricter = evaluator.evaluate(24)
    assert stricter.cached is True
    assert stricter.passed is False
    assert any("target_vmaf 99.0" in reason for reason in stricter.fail_reasons)
    assert len(runner.calls) == 1 and vmaf.calls == 1

    # 放宽约束后同样按当前配置重算为通过
    config.quality.target_vmaf = 90.0
    config.quality.p5_minimum = 80.0
    relaxed = evaluator.evaluate(24)
    assert relaxed.cached is True
    assert relaxed.passed is True
    assert relaxed.fail_reasons == []
    assert len(runner.calls) == 1 and vmaf.calls == 1


def test_candidate_evaluator_cache_invalidates_on_context_change(app_paths, tmp_path: Path) -> None:
    runner = _FakeRunner()
    vmaf = _FakeEvaluator()
    config = default_config()
    evaluator, _ = _evaluator(app_paths, tmp_path, runner=runner, evaluator=vmaf, config=config)
    first = evaluator.evaluate(24)
    assert first.cached is False
    assert len(runner.calls) == 1
    # 修改 VMAF 模型 -> 上下文变化 -> 必须重新评估
    config.vmaf.model = "version=vmaf_v0.6.1-custom"
    second = evaluator.evaluate(24)
    assert second.cached is False
    assert len(runner.calls) == 2 and vmaf.calls == 2
    # 禁用缓存后不再命中
    third_config = default_config()
    third_config.search.cache_enabled = False
    runner2 = _FakeRunner()
    vmaf2 = _FakeEvaluator()
    other_paths = AppPaths.from_root(tmp_path / "other_data")
    other_paths.ensure()
    evaluator3, _ = _evaluator(
        other_paths, tmp_path / "case3", runner=runner2, evaluator=vmaf2, config=third_config
    )
    evaluator3.evaluate(24)
    evaluator3.evaluate(24)
    assert len(runner2.calls) == 2
    assert list(other_paths.cache_dir.glob("*.json")) == []

