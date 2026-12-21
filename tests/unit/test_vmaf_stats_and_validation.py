from __future__ import annotations

import math
from pathlib import Path

import pytest

from avenc.errors import AvencError, EvaluatorError
from avenc.evaluators.base import BaseVmafEvaluator, parse_vmaf_log_json
from avenc.evaluators.libvmaf_cpu import LibVmafCpuEvaluator
from avenc.evaluators.libvmaf_cuda import LibVmafCudaEvaluator
from avenc.evaluators.stats import (
    aggregate_vmaf_results,
    expected_scored_frames,
    nearest_rank_percentile,
    summarize_frames,
)
from avenc.models.media_info import MediaInfo, VideoStream
from avenc.models.quality_result import FrameScore, VmafResult


def _video(
    *,
    width: int = 1920,
    height: int = 1080,
    pix_fmt: str = "yuv420p",
    fps: float = 30.0,
    frames: int | None = 150,
    duration: float = 5.0,
    color_transfer: str | None = "bt709",
    color_primaries: str | None = "bt709",
    color_space: str | None = "bt709",
    codec_name: str = "hevc",
    start_time: float | None = None,
    time_base: str | None = None,
) -> MediaInfo:
    return MediaInfo(
        path="x.mkv",
        duration=duration,
        video_streams=[
            VideoStream(
                index=0,
                codec_name=codec_name,
                width=width,
                height=height,
                pix_fmt=pix_fmt,
                r_frame_rate="30/1",
                avg_frame_rate="30/1",
                fps=fps,
                duration=duration,
                nb_frames=frames,
                time_base=time_base,
                start_time=start_time,
                color_transfer=color_transfer,
                color_primaries=color_primaries,
                color_space=color_space,
            )
        ],
    )


class _StubEvaluator(BaseVmafEvaluator):
    """仅用于测试输入对校验，不执行真实进程。"""

    def __init__(self, backend: str = "cpu", allow_conversion: bool = False) -> None:
        self.backend = backend  # type: ignore[assignment]
        self.name = "libvmaf_cuda" if backend == "cuda" else "libvmaf_cpu"
        self.filter_name = "libvmaf_cuda" if backend == "cuda" else "libvmaf"
        self.supported_pixel_formats = (
            list(LibVmafCudaEvaluator.supported_pixel_formats)
            if backend == "cuda"
            else list(LibVmafCpuEvaluator.supported_pixel_formats)
        )
        self.allow_pixel_format_conversion = allow_conversion
        self._filter_help = None

    def detect_capabilities(self, env):  # type: ignore[no-untyped-def, override]
        raise NotImplementedError

    def build_input_args(self, request, pix_fmt_cuda=None):  # type: ignore[no-untyped-def, override]
        return []

    def build_filtergraph(self, request, log_filename, pix_fmt_cuda=None):  # type: ignore[no-untyped-def, override]
        return ""

    def validate_backend_pixel_format(self, distorted, reference):  # type: ignore[no-untyped-def, override]
        if self.backend == "cuda":
            return LibVmafCudaEvaluator.validate_backend_pixel_format(self, distorted, reference)
        return None


def test_nearest_rank_percentile_rule() -> None:
    values = list(range(1, 101))  # N=100
    assert nearest_rank_percentile(values, 0.05) == 5  # ceil(0.05*100)-1 = 4 -> value 5
    assert nearest_rank_percentile(values, 0.01) == 1  # ceil(1)-1 = 0 -> value 1
    assert nearest_rank_percentile(values, 0.5) == 50
    assert nearest_rank_percentile(values, 1.0) == 100
    assert nearest_rank_percentile([42.0], 0.05) == 42.0
    # 非排序输入也应正确处理
    assert nearest_rank_percentile([3.0, 1.0, 2.0], 0.05) == 1.0


def test_summarize_frames_mean_p5_p1() -> None:
    frames = [FrameScore(frame_num=i, vmaf=float(i)) for i in range(1, 101)]
    summary = summarize_frames(frames)
    assert summary["frame_count"] == 100
    assert summary["mean_vmaf"] == pytest.approx(50.5)
    assert summary["p5_vmaf"] == 5.0
    assert summary["p1_vmaf"] == 1.0
    with pytest.raises(ValueError):
        summarize_frames([])


def test_aggregate_over_segments_uses_all_frames() -> None:
    r1 = VmafResult(
        backend="cpu",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
        reference_path="ref1",
        distorted_path="dist1",
        frames=[FrameScore(frame_num=0, vmaf=90.0), FrameScore(frame_num=2, vmaf=100.0)],
    )
    r2 = VmafResult(
        backend="cpu",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
        reference_path="ref2",
        distorted_path="dist2",
        frames=[FrameScore(frame_num=0, vmaf=80.0), FrameScore(frame_num=2, vmaf=100.0)],
    )
    agg = aggregate_vmaf_results(
        [(0, 0.0, 5.0, r1), (1, 10.0, 5.0, r2)],
        backend="cpu",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
    )
    assert agg.frame_count == 4
    assert agg.mean_vmaf == pytest.approx(92.5)
    # 排序 [80,90,100,100]；P5: ceil(0.2)-1=0 -> 80；P1 -> 80
    assert agg.p5_vmaf == 80.0
    assert agg.p1_vmaf == 80.0
    assert len(agg.segments) == 2
    assert agg.segments[0].mean_vmaf == pytest.approx(95.0)
    assert agg.segments[1].mean_vmaf == pytest.approx(90.0)
    assert agg.segments[0].index == 0 and agg.segments[1].start == 10.0


def test_expected_scored_frames() -> None:
    assert expected_scored_frames(150, 2) == 75
    assert expected_scored_frames(151, 2) == 76
    assert expected_scored_frames(150, 1) == 150
    assert expected_scored_frames(0, 2) == 0


def test_parse_vmaf_log_json() -> None:
    raw = {
        "version": "2.3.1",
        "frames": [
            {"frameNum": 0, "metrics": {"vmaf": 97.5}},
            {"frameNum": 2, "metrics": {"vmaf": 93.25}},
            {"frameNum": 4, "metrics": {"vmaf": 95.0}},
        ],
        "pooled_metrics": {"vmaf": {"min": 93.25, "max": 97.5, "mean": 95.25}},
    }
    frames, pooled = parse_vmaf_log_json(raw)
    assert [f.vmaf for f in frames] == [97.5, 93.25, 95.0]
    assert [f.frame_num for f in frames] == [0, 2, 4]
    assert pooled["mean"] == pytest.approx(95.25)


def test_parse_vmaf_log_json_errors() -> None:
    with pytest.raises(EvaluatorError) as excinfo:
        parse_vmaf_log_json({"frames": []})
    assert excinfo.value.code == "vmaf_no_frames"
    with pytest.raises(EvaluatorError) as excinfo:
        parse_vmaf_log_json({"frames": [{"frameNum": 0, "metrics": {}}]})
    assert excinfo.value.code == "vmaf_no_frames"
    with pytest.raises(EvaluatorError):
        parse_vmaf_log_json({"frames": "not-a-list"})  # type: ignore[dict-item]


def test_validate_input_pair_ok() -> None:
    evaluator = _StubEvaluator("cpu")
    evaluator.validate_input_pair(_video(), _video())


def test_validate_input_pair_resolution_mismatch() -> None:
    evaluator = _StubEvaluator("cpu")
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(_video(width=1280), _video(width=1920))
    assert excinfo.value.code == "vmaf_timeline_mismatch"


def test_validate_input_pair_frame_count_mismatch() -> None:
    evaluator = _StubEvaluator("cpu")
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(_video(frames=150, duration=5.0), _video(frames=140, duration=5.0))
    assert excinfo.value.code == "vmaf_frame_count_mismatch"


def test_validate_input_pair_skips_frame_check_without_both_nb_frames() -> None:
    evaluator = _StubEvaluator("cpu")
    # 仅一侧有 nb_frames 时不做前置帧数拦截，交由评分后的分层计数校验
    evaluator.validate_input_pair(_video(frames=None, duration=5.0), _video(frames=140, duration=5.0))
    evaluator.validate_input_pair(_video(frames=None, duration=5.0), _video(frames=None, duration=5.0))


class _FakeCountProbe:
    def __init__(
        self,
        packets: tuple[int | None, int | None] = (None, None),
        frames: tuple[int | None, int | None] = (None, None),
        packet_error: Exception | None = None,
        frame_error: Exception | None = None,
    ) -> None:
        self.packets = packets
        self.frames = frames
        self.packet_error = packet_error
        self.frame_error = frame_error
        self.packet_calls = 0
        self.frame_calls = 0

    def count_video_packets(self, path: Path, *, strict: bool = False) -> int | None:
        assert strict
        self.packet_calls += 1
        if self.packet_error is not None:
            raise self.packet_error
        return self.packets[0] if "ref" in path.name else self.packets[1]

    def count_video_frames(self, path: Path, *, strict: bool = False) -> int | None:
        assert strict
        self.frame_calls += 1
        if self.frame_error is not None:
            raise self.frame_error
        return self.frames[0] if "ref" in path.name else self.frames[1]


def _scored_frames(count: int) -> list[FrameScore]:
    return [FrameScore(frame_num=i, vmaf=95.0) for i in range(count)]


def _tail_dist_info() -> MediaInfo:
    """模拟 MKV 片尾片段：容器时长虚高（5.039s → 估算 151 帧），nb_frames 不可用。"""
    info = _video(fps=29.97, frames=149, duration=5.039)
    info.video_streams[0].nb_frames = None
    return info


def _make_count_evaluator(probe: _FakeCountProbe) -> _StubEvaluator:
    evaluator = _StubEvaluator("cpu")
    evaluator.ffprobe = probe  # type: ignore[assignment]
    return evaluator


def test_scored_frame_count_prefers_manifest_expected_without_fallback() -> None:
    probe = _FakeCountProbe()
    evaluator = _make_count_evaluator(probe)
    evaluator._check_scored_frame_count(
        _scored_frames(149),
        _tail_dist_info(),
        1,
        149,
        reference_path=Path("ref.mkv"),
        distorted_path=Path("dist.mkv"),
    )
    assert probe.packet_calls == 0
    assert probe.frame_calls == 0


def test_scored_frame_count_falls_back_to_packet_counts() -> None:
    probe = _FakeCountProbe(packets=(149, 149), frames=(0, 0))
    evaluator = _make_count_evaluator(probe)
    evaluator._check_scored_frame_count(
        _scored_frames(149),
        _tail_dist_info(),
        1,
        None,
        reference_path=Path("ref.mkv"),
        distorted_path=Path("dist.mkv"),
    )
    assert probe.packet_calls == 2
    assert probe.frame_calls == 0


def test_scored_frame_count_falls_back_to_decoded_frames() -> None:
    probe = _FakeCountProbe(packets=(151, 149), frames=(149, 149))
    evaluator = _make_count_evaluator(probe)
    evaluator._check_scored_frame_count(
        _scored_frames(149),
        _tail_dist_info(),
        1,
        None,
        reference_path=Path("ref.mkv"),
        distorted_path=Path("dist.mkv"),
    )
    assert probe.packet_calls == 2
    assert probe.frame_calls == 2


def test_scored_frame_count_raises_when_alignment_unconfirmed() -> None:
    probe = _FakeCountProbe(packets=(151, 149), frames=(150, 140))
    evaluator = _make_count_evaluator(probe)
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator._check_scored_frame_count(
            _scored_frames(149),
            _tail_dist_info(),
            1,
            None,
            reference_path=Path("ref.mkv"),
            distorted_path=Path("dist.mkv"),
        )
    assert excinfo.value.code == "vmaf_frame_count_mismatch"
    assert excinfo.value.details["actual"] == 149
    assert excinfo.value.details["expected"] == 151
    assert excinfo.value.details["reference_packets"] == 151
    assert excinfo.value.details["distorted_packets"] == 149
    assert excinfo.value.details["reference_decoded_frames"] == 150
    assert excinfo.value.details["distorted_decoded_frames"] == 140


def test_scored_frame_count_rejects_one_frame_difference() -> None:
    probe = _FakeCountProbe(packets=(150, 149), frames=(150, 149))
    evaluator = _make_count_evaluator(probe)
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator._check_scored_frame_count(
            _scored_frames(149),
            _tail_dist_info(),
            1,
            None,
            reference_path=Path("ref.mkv"),
            distorted_path=Path("dist.mkv"),
        )
    assert excinfo.value.code == "vmaf_frame_count_mismatch"


def test_scored_frame_count_rejects_scored_count_off_by_one() -> None:
    probe = _FakeCountProbe(packets=(149, 149), frames=(149, 149))
    evaluator = _make_count_evaluator(probe)
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator._check_scored_frame_count(
            _scored_frames(148),
            _tail_dist_info(),
            1,
            None,
            reference_path=Path("ref.mkv"),
            distorted_path=Path("dist.mkv"),
        )
    assert excinfo.value.code == "vmaf_frame_count_mismatch"


def test_scored_frame_count_propagates_count_errors() -> None:
    probe = _FakeCountProbe(packet_error=AvencError("process_timeout", "ffprobe 计数超时"))
    evaluator = _make_count_evaluator(probe)
    with pytest.raises(AvencError) as excinfo:
        evaluator._check_scored_frame_count(
            _scored_frames(149),
            _tail_dist_info(),
            1,
            None,
            reference_path=Path("ref.mkv"),
            distorted_path=Path("dist.mkv"),
        )
    assert excinfo.value.code == "process_timeout"
    assert probe.frame_calls == 0


def test_scored_frame_count_unverifiable_raises_ffprobe_failed() -> None:
    probe = _FakeCountProbe(packets=(None, None), frames=(None, None))
    evaluator = _make_count_evaluator(probe)
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator._check_scored_frame_count(
            _scored_frames(149),
            _tail_dist_info(),
            1,
            None,
            reference_path=Path("ref.mkv"),
            distorted_path=Path("dist.mkv"),
        )
    assert excinfo.value.code == "ffprobe_failed"
    assert excinfo.value.details["reference_packets"] is None
    assert excinfo.value.details["distorted_decoded_frames"] is None


def test_validate_input_pair_fps_and_duration_mismatch() -> None:
    evaluator = _StubEvaluator("cpu")
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(_video(fps=25.0), _video(fps=30.0))
    assert excinfo.value.code == "vmaf_timeline_mismatch"
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(_video(duration=4.0, frames=150), _video(duration=5.0, frames=150))
    assert excinfo.value.code == "vmaf_timeline_mismatch"


def test_validate_input_pair_pixel_format_mismatch_not_converted() -> None:
    evaluator = _StubEvaluator("cpu", allow_conversion=False)
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(_video(pix_fmt="yuv420p10le"), _video(pix_fmt="yuv420p"))
    assert excinfo.value.code == "vmaf_pixel_format_mismatch"
    # 明确授权后才允许
    allowed = _StubEvaluator("cpu", allow_conversion=True)
    allowed.validate_input_pair(_video(pix_fmt="yuv420p10le"), _video(pix_fmt="yuv420p"))


def test_validate_input_pair_unsupported_cpu_pixel_format() -> None:
    evaluator = _StubEvaluator("cpu")
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(_video(pix_fmt="rgb24"), _video(pix_fmt="rgb24"))
    assert excinfo.value.code == "vmaf_pixel_format_unsupported"


def test_cuda_pixel_format_policy() -> None:
    cuda = LibVmafCudaEvaluator.__new__(LibVmafCudaEvaluator)
    cuda.allow_pixel_format_conversion = False
    cuda._conversion_notice = None
    assert cuda.validate_backend_pixel_format(_video(pix_fmt="yuv420p"), _video(pix_fmt="yuv420p")) == "yuv420p"
    with pytest.raises(EvaluatorError) as excinfo:
        cuda.validate_backend_pixel_format(_video(pix_fmt="yuv420p10le"), _video(pix_fmt="yuv420p10le"))
    assert excinfo.value.code == "vmaf_cuda_pixel_format_unsupported"
    # 10-bit 不得静默转 8-bit
    cuda.allow_pixel_format_conversion = True
    assert cuda.validate_backend_pixel_format(_video(pix_fmt="yuv420p10le"), _video(pix_fmt="yuv420p10le")) == "yuv420p"
    assert cuda._conversion_notice is not None and "yuv420p10le" in cuda._conversion_notice


def test_validate_input_pair_pts_start_and_time_base() -> None:
    evaluator = _StubEvaluator(backend="cpu")
    # 起点/时间基一致（或缺失）通过
    evaluator.validate_input_pair(
        _video(start_time=0.0, time_base="1/1000"),
        _video(start_time=0.0, time_base="1/1000"),
    )
    evaluator.validate_input_pair(_video(start_time=None, time_base=None), _video())
    # 半帧以内（30fps 下 1/60s）的 PTS 起点取整误差允许通过
    evaluator.validate_input_pair(
        _video(start_time=0.010, time_base="1/1000"),
        _video(start_time=0.0, time_base="1/1000"),
    )
    with pytest.raises(EvaluatorError) as exc:
        evaluator.validate_input_pair(
            _video(start_time=1.0 / 30.0, time_base="1/1000"),
            _video(start_time=0.0, time_base="1/1000"),
        )
    assert exc.value.code == "vmaf_timeline_mismatch"
    assert "PTS 起点不一致" in exc.value.message
    with pytest.raises(EvaluatorError) as tb_exc:
        evaluator.validate_input_pair(
            _video(start_time=0.0, time_base="1/90000"),
            _video(start_time=0.0, time_base="1/1000"),
        )
    assert tb_exc.value.code == "vmaf_timeline_mismatch"
    assert "时间基不一致" in tb_exc.value.message


def test_validate_input_pair_color_metadata_mismatch() -> None:
    evaluator = _StubEvaluator("cpu")
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(
            _video(color_transfer="smpte2084"), _video(color_transfer="bt709")
        )
    assert excinfo.value.code == "vmaf_timeline_mismatch"


def test_cuda_validate_input_pair_reports_cuda_pixel_format_error() -> None:
    evaluator = LibVmafCudaEvaluator.__new__(LibVmafCudaEvaluator)
    evaluator.allow_pixel_format_conversion = False
    evaluator._conversion_notice = None
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator.validate_input_pair(
            _video(pix_fmt="rgb24"), _video(pix_fmt="rgb24")
        )
    assert excinfo.value.code == "vmaf_cuda_pixel_format_unsupported"
    with pytest.raises(EvaluatorError) as excinfo2:
        evaluator.validate_input_pair(
            _video(pix_fmt="yuv420p10le"), _video(pix_fmt="yuv420p10le")
        )
    assert excinfo2.value.code == "vmaf_cuda_pixel_format_unsupported"


def test_cpu_evaluator_rejects_unsupported_filter_options() -> None:
    from avenc.services.ffmpeg import CapabilityOption, FilterHelp

    class _FakeFFmpeg:
        def filter_help(self, name: str) -> FilterHelp:
            return FilterHelp(
                name=name,
                options={
                    "log_path": CapabilityOption(name="log_path", type="string"),
                    "log_fmt": CapabilityOption(name="log_fmt", type="string"),
                    "model": CapabilityOption(name="model", type="string"),
                },
            )

    evaluator = LibVmafCpuEvaluator.__new__(LibVmafCpuEvaluator)
    evaluator.ffmpeg = _FakeFFmpeg()  # type: ignore[assignment]
    evaluator._filter_help = None
    from avenc.evaluators.base import VmafRequest

    request = VmafRequest(
        reference_path="ref.mkv",
        distorted_path="dist.mkv",
        log_path="log.json",
        n_subsample=2,
        threads=0,
    )
    with pytest.raises(EvaluatorError) as excinfo:
        evaluator._validate_supported_options(request)
    assert excinfo.value.code == "vmaf_option_unsupported"
    # n_subsample=1 时不依赖该选项
    request_ok = request.model_copy(update={"n_subsample": 1})
    evaluator._validate_supported_options(request_ok)
    request_threads = request.model_copy(update={"n_subsample": 1, "threads": 4})
    with pytest.raises(EvaluatorError) as excinfo_threads:
        evaluator._validate_supported_options(request_threads)
    assert excinfo_threads.value.code == "vmaf_option_unsupported"


def test_cpu_filtergraph_contains_required_options() -> None:
    from avenc.evaluators.base import VmafRequest

    evaluator = LibVmafCpuEvaluator.__new__(LibVmafCpuEvaluator)
    evaluator._use_videotoolbox_decode = False
    request = VmafRequest(
        reference_path="ref.mkv",
        distorted_path="dist.mkv",
        log_path="log.json",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
        threads=0,
    )
    graph = evaluator.build_filtergraph(request, "vmaf_log.json")
    assert "setpts=PTS-STARTPTS" in graph
    assert "libvmaf=" in graph
    assert "n_subsample=2" in graph
    assert "log_fmt=json" in graph
    assert "log_path=vmaf_log.json" in graph
    assert graph.count("setpts=PTS-STARTPTS") == 2
    assert math.isfinite(95.0)


def test_encoder_option_numeric_range_validation() -> None:
    from avenc.encoders.hevc_nvenc import HevcNvencAdapter
    from avenc.errors import EncoderError
    from avenc.models.encode_config import EncodeConfig, default_config
    from avenc.services.ffmpeg import CapabilityOption, EncoderHelp

    adapter = HevcNvencAdapter(default_config())
    options = {
        name: CapabilityOption(name=name) for name in ("preset", "tune", "rc", "multipass", "spatial-aq", "temporal-aq")
    }
    # 模拟当前编码器仅支持 aq-strength 1..7，而配置默认值为 8
    options["aq-strength"] = CapabilityOption(name="aq-strength", type="int", min_value=1.0, max_value=7.0)
    options["rc-lookahead"] = CapabilityOption(name="rc-lookahead", type="int", min_value=0.0, max_value=32.0)
    adapter._help = EncoderHelp(name="hevc_nvenc", options=options)
    encode_cfg = EncodeConfig(encoder="hevc_nvenc", pix_fmt="nv12", output_extension="mkv", container_format="matroska")
    with pytest.raises(EncoderError) as excinfo:
        adapter.build_video_args(encode_cfg, 24)
    assert excinfo.value.code == "nvenc_option_unsupported"
    assert any("aq-strength=8" in item for item in excinfo.value.details["invalid_options"])
    # 范围内数值应通过校验
    adapter.config.nvidia.hevc.aq_strength = 7
    adapter.hevc_config = adapter.config.nvidia.hevc
    assert "-aq-strength" in adapter.build_video_args(encode_cfg, 24)


def test_videotoolbox_fallback_only_for_decode_failures() -> None:
    evaluator = LibVmafCpuEvaluator.__new__(LibVmafCpuEvaluator)
    decode_exc = EvaluatorError(
        "vmaf_failed", "ffmpeg failed", details={"stderr_tail": "VideoToolbox decoder error: bad data"}
    )
    assert evaluator._is_videotoolbox_decode_failure(decode_exc) is True
    validation_exc = EvaluatorError(
        "vmaf_pixel_format_mismatch", "mismatch", details={"stderr_tail": "videotoolbox"}
    )
    assert evaluator._is_videotoolbox_decode_failure(validation_exc) is False
    filter_exc = EvaluatorError(
        "vmaf_failed", "ffmpeg failed", details={"stderr_tail": "libvmaf filter error"}
    )
    assert evaluator._is_videotoolbox_decode_failure(filter_exc) is False


def test_cuda_acceleration_options_control_decode_and_scale_filters() -> None:
    from avenc.evaluators.base import VmafRequest

    class _FakeFFmpeg:
        def __init__(self, filters: list[str]) -> None:
            self._filters = filters

        def list_filters(self) -> dict[str, str]:
            return dict.fromkeys(self._filters, "")

    def _make(filters: list[str], **attrs: object) -> LibVmafCudaEvaluator:
        evaluator = LibVmafCudaEvaluator.__new__(LibVmafCudaEvaluator)
        evaluator.ffmpeg = _FakeFFmpeg(filters)  # type: ignore[assignment]
        evaluator._scale_filter = None
        evaluator._filter_help = None
        for key, value in attrs.items():
            setattr(evaluator, key, value)
        return evaluator

    request = VmafRequest(
        reference_path="ref.mkv",
        distorted_path="dist.mkv",
        log_path="log.json",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
        threads=0,
    )
    default = _make(["scale_cuda", "scale_npp"])
    assert default.build_input_args(request)[0] == "-hwaccel"
    assert "scale_cuda=format=yuv420p" in default.build_filtergraph(request, "vmaf_log.json")
    assert "hwupload_cuda" not in default.build_filtergraph(request, "vmaf_log.json")

    # scale_cuda=false + scale_npp=auto：回退到 scale_npp
    npp_auto = _make(["scale_npp"], use_scale_cuda=False, scale_npp="auto")
    graph = npp_auto.build_filtergraph(request, "vmaf_log.json")
    assert "scale_npp=format=yuv420p" in graph
    assert "scale_cuda" not in graph

    # scale_npp=true 但滤镜不存在：明确失败
    forced_npp = _make(["scale_cuda"], scale_npp=True)
    with pytest.raises(EvaluatorError) as excinfo:
        forced_npp.build_filtergraph(request, "vmaf_log.json")
    assert excinfo.value.code == "vmaf_cuda_unavailable"
    assert forced_npp.build_input_args(request)[:1] == ["-hwaccel"]

    # scale_cuda=false 且 scale_npp=false：明确失败，不静默忽略
    disabled = _make(["scale_cuda", "scale_npp"], use_scale_cuda=False, scale_npp=False)
    with pytest.raises(EvaluatorError) as excinfo2:
        disabled.build_filtergraph(request, "vmaf_log.json")
    assert excinfo2.value.code == "vmaf_cuda_unavailable"

    # nvdec=false：软件解码 + hwupload_cuda
    sw_decode = _make(["scale_cuda"], use_nvdec=False)
    assert sw_decode.build_input_args(request) == ["-i", "dist.mkv", "-i", "ref.mkv"]
    sw_graph = sw_decode.build_filtergraph(request, "vmaf_log.json")
    assert sw_graph.count("hwupload_cuda") == 2
    assert "scale_cuda=format=yuv420p" in sw_graph
    assert sw_decode.decoder_name() == "software decode + hwupload_cuda"


def test_cuda_per_input_decode_chain_handles_ffv1_reference() -> None:
    from avenc.evaluators.base import VmafRequest

    class _FakeFFmpeg:
        def list_filters(self) -> dict[str, str]:
            return {"scale_cuda": ""}

    def _make() -> LibVmafCudaEvaluator:
        evaluator = LibVmafCudaEvaluator.__new__(LibVmafCudaEvaluator)
        evaluator.ffmpeg = _FakeFFmpeg()  # type: ignore[assignment]
        evaluator._scale_filter = "scale_cuda"
        evaluator._filter_help = None
        evaluator._active_request = None
        evaluator.use_nvdec = True
        evaluator.use_scale_cuda = True
        evaluator.scale_npp = "auto"
        return evaluator

    request = VmafRequest(
        reference_path="ref.mkv",
        distorted_path="dist.mkv",
        log_path="log.json",
        model="version=vmaf_v0.6.1",
        n_subsample=2,
        reference_info=_video(codec_name="ffv1"),
        distorted_info=_video(codec_name="hevc"),
    )
    evaluator = _make()
    args = evaluator.build_input_args(request)
    # 失真输入（HEVC）走 NVDEC，参考输入（FFV1）不加 hwaccel，由滤镜图软件解码上传
    assert args == [
        "-hwaccel",
        "cuda",
        "-hwaccel_output_format",
        "cuda",
        "-i",
        "dist.mkv",
        "-i",
        "ref.mkv",
    ]
    graph = evaluator.build_filtergraph(request, "vmaf_log.json")
    assert "[0:v]setpts=PTS-STARTPTS,scale_cuda=format=yuv420p[d]" in graph
    assert "[1:v]setpts=PTS-STARTPTS,hwupload_cuda,scale_cuda=format=yuv420p[r]" in graph
    assert evaluator._decode_summary(request) == (
        "mixed (distorted: nvdec; reference: software decode + hwupload_cuda)"
    )

    # 两个输入都是 FFV1（如验证阶段）：都不使用 hwaccel，均走 hwupload_cuda
    ffv1_request = request.model_copy(
        update={
            "distorted_info": _video(codec_name="ffv1"),
            "reference_info": _video(codec_name="ffv1"),
        }
    )
    assert evaluator.build_input_args(ffv1_request) == ["-i", "dist.mkv", "-i", "ref.mkv"]
    ffv1_graph = evaluator.build_filtergraph(ffv1_request, "vmaf_log.json")
    assert ffv1_graph.count("hwupload_cuda") == 2

    # 两个输入都是 NVDEC 支持的 codec：保持原有 NVDEC 路径
    hevc_request = request.model_copy(
        update={
            "distorted_info": _video(codec_name="av1"),
            "reference_info": _video(codec_name="h264"),
        }
    )
    hevc_args = evaluator.build_input_args(hevc_request)
    assert hevc_args.count("-hwaccel") == 2
    assert "hwupload_cuda" not in evaluator.build_filtergraph(hevc_request, "vmaf_log.json")
