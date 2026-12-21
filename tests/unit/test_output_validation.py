from __future__ import annotations

from pathlib import Path

import pytest

from avenc.errors import OutputError
from avenc.models.encode_config import AppConfig, default_config
from avenc.models.media_info import (
    AudioStream,
    ChapterInfo,
    MediaInfo,
    OtherStream,
    SubtitleStream,
    VideoStream,
)
from avenc.services.ffmpeg import FFmpegService
from avenc.services.output_manager import (
    build_stream_policy,
    commit_output,
    decode_stderr_has_fatal,
    infer_container,
    isolate_temp_file,
    resolve_output_path,
    run_decode_checks,
    temp_output_path,
    validate_output_info,
)
from avenc.services.process_runner import ProcessResult


def _video(**overrides: object) -> VideoStream:
    data: dict[str, object] = {
        "index": 0,
        "codec_name": "h264",
        "width": 1280,
        "height": 720,
        "pix_fmt": "yuv420p",
        "bit_depth": 8,
        "r_frame_rate": "30/1",
        "avg_frame_rate": "30/1",
        "fps": 30.0,
        "duration": 12.0,
        "nb_frames": 360,
        "color_range": "tv",
        "color_space": "bt709",
        "color_transfer": "bt709",
        "color_primaries": "bt709",
    }
    data.update(overrides)
    return VideoStream(**data)  # type: ignore[arg-type]


def _media(path: str = "input.mkv", **overrides: object) -> MediaInfo:
    data: dict[str, object] = {
        "path": path,
        "format_name": "matroska,webm",
        "duration": 12.0,
        "size": 1000,
        "video_streams": [_video()],
        "audio_streams": [AudioStream(index=1, codec_name="aac", channels=2)],
        "subtitle_streams": [SubtitleStream(index=2, codec_name="subrip")],
        "chapters": [ChapterInfo(index=0, start_time=0.0, end_time=12.0, title="c1")],
    }
    data.update(overrides)
    return MediaInfo(**data)  # type: ignore[arg-type]


def test_resolve_output_path_default_and_safety(tmp_path: Path) -> None:
    src = tmp_path / "movie.mkv"
    src.write_bytes(b"x")
    out = resolve_output_path(src, output=None, output_dir=None, overwrite=False)
    assert out == (tmp_path / "movie.avenc.mkv").resolve()
    with pytest.raises(OutputError) as same:
        resolve_output_path(src, output=src, output_dir=None, overwrite=True)
    assert same.value.code == "input_output_same"
    existing = tmp_path / "existing.mkv"
    existing.write_bytes(b"old")
    with pytest.raises(OutputError) as exists:
        resolve_output_path(src, output=existing, output_dir=None, overwrite=False)
    assert exists.value.code == "output_exists"
    allowed = resolve_output_path(src, output=existing, output_dir=None, overwrite=True)
    assert allowed == existing.resolve()
    with pytest.raises(OutputError) as ext:
        resolve_output_path(src, output=tmp_path / "x.avi", output_dir=None, overwrite=False)
    assert ext.value.code == "container_incompatible"


def test_resolve_output_path_create_parents_false_does_not_create_dirs(tmp_path: Path) -> None:
    src = tmp_path / "movie.mkv"
    src.write_bytes(b"x")
    target = tmp_path / "newdir" / "sub" / "out.mkv"
    out = resolve_output_path(
        src,
        output=target,
        output_dir=None,
        overwrite=True,
        check_overwrite=False,
        create_parents=False,
    )
    assert out == target.resolve()
    assert not target.parent.exists()


class _StaticResultRunner:
    def __init__(self, result: ProcessResult) -> None:
        self.result = result

    def run(self, command: list[str], **kwargs: object) -> ProcessResult:
        return ProcessResult(
            command=command,
            returncode=self.result.returncode,
            stderr_tail=self.result.stderr_tail,
        )


def test_decode_checks_use_exit_code_as_primary_and_classify_stderr() -> None:
    assert decode_stderr_has_fatal("Error while decoding stream #0:0") is True
    assert decode_stderr_has_fatal("File ended prematurely at pos. 10") is True
    assert decode_stderr_has_fatal("some benign notice") is False
    ffmpeg = FFmpegService(_StaticResultRunner(ProcessResult()), executable="ffmpeg")

    benign = run_decode_checks(
        _StaticResultRunner(ProcessResult(returncode=0, stderr_tail="benign notice")),  # type: ignore[arg-type]
        ffmpeg,
        Path("out.mkv"),
        10.0,
        [0.0],
        timeout=5,
    )
    assert benign[0].ok is True
    assert benign[0].warnings

    fatal = run_decode_checks(
        _StaticResultRunner(ProcessResult(returncode=0, stderr_tail="File ended prematurely")),  # type: ignore[arg-type]
        ffmpeg,
        Path("out.mkv"),
        10.0,
        [0.0],
        timeout=5,
    )
    assert fatal[0].ok is False
    assert fatal[0].warnings == []

    nonzero = run_decode_checks(
        _StaticResultRunner(ProcessResult(returncode=1, stderr_tail="")),  # type: ignore[arg-type]
        ffmpeg,
        Path("out.mkv"),
        10.0,
        [0.0],
        timeout=5,
    )
    assert nonzero[0].ok is False


def test_temp_output_keeps_extension_and_directory(tmp_path: Path) -> None:
    final = tmp_path / "dir" / "movie.mkv"
    temp = temp_output_path(final, "t_123")
    assert temp.suffix == ".mkv"
    assert temp.parent == final.parent
    assert ".partial.t_123" in temp.name


def test_stream_policy_mkv_copies_all_streams() -> None:
    info = _media()
    policy = build_stream_policy(info, infer_container(Path("out.mkv")), default_config())
    assert policy.map_args == ["-map", "0:0", "-map", "0:1", "-map", "0:2"]
    assert policy.copied_audio_indices == [1]
    assert policy.copied_subtitle_indices == [2]
    assert policy.copied_chapters
    assert policy.expected_counts == {
        "video": 1,
        "audio": 1,
        "subtitle": 1,
        "attachment": 0,
        "data": 0,
        "chapters": 1,
    }
    assert "copy" in policy.codec_args
    assert policy.chapters_args == ["-map_chapters", "0"]
    assert policy.metadata_args == ["-map_metadata", "0"]


def test_stream_policy_mp4_rejects_incompatible_subtitle_by_default() -> None:
    info = _media()
    with pytest.raises(OutputError) as exc:
        build_stream_policy(info, infer_container(Path("out.mp4")), default_config())
    assert exc.value.code == "stream_copy_incompatible"
    assert exc.value.details["stream"]["index"] == 2
    assert exc.value.details["stream"]["type"] == "subtitle"
    assert exc.value.details["stream"]["codec"] == "subrip"


def test_stream_policy_mp4_drop_policy_records_dropped_stream() -> None:
    cfg = default_config()
    cfg.streams.unsupported_stream_policy = "drop"
    info = _media()
    policy = build_stream_policy(info, infer_container(Path("out.mp4")), cfg)
    assert [s["index"] for s in policy.dropped_streams] == [2]
    assert policy.expected_counts["subtitle"] == 0
    assert policy.expected_counts["audio"] == 1
    assert any("丢弃流 #2" in note for note in policy.notes)


def test_stream_policy_mp4_allows_mov_text_subtitles() -> None:
    info = _media(subtitle_streams=[SubtitleStream(index=2, codec_name="mov_text")])
    policy = build_stream_policy(info, infer_container(Path("out.mp4")), default_config())
    assert policy.copied_subtitle_indices == [2]


def test_stream_policy_rejects_attachment_in_mp4() -> None:
    info = _media(
        subtitle_streams=[],
        other_streams=[
            OtherStream(index=3, codec_type="attachment", codec_name="ttf", filename="font.ttf")
        ],
    )
    with pytest.raises(OutputError) as exc:
        build_stream_policy(info, infer_container(Path("out.mp4")), default_config())
    assert exc.value.code == "stream_copy_incompatible"
    assert exc.value.details["stream"]["type"] == "attachment"


def test_stream_policy_keeps_attached_pic_in_mkv() -> None:
    info = _media(
        other_streams=[
            OtherStream(index=3, codec_type="video", codec_name="mjpeg", attached_pic=True)
        ]
    )
    policy = build_stream_policy(info, infer_container(Path("out.mkv")), default_config())
    assert policy.attached_pic_indices == [3]
    assert policy.expected_counts["video"] == 2
    assert "attached_pic" in policy.disposition_args


def _output_matching(**overrides: object) -> MediaInfo:
    video = _video(index=0, codec_name="hevc")
    for key, value in overrides.items():
        setattr(video, key, value)
    return MediaInfo(
        path="out.mkv",
        duration=12.0,
        video_streams=[video],
        audio_streams=[AudioStream(index=1, codec_name="aac")],
        subtitle_streams=[SubtitleStream(index=2, codec_name="subrip")],
        chapters=[ChapterInfo(index=0, start_time=0.0, end_time=12.0)],
    )


def test_validate_output_info_success() -> None:
    info = _media()
    policy = build_stream_policy(info, infer_container(Path("out.mkv")), default_config())
    checks = validate_output_info(
        info,
        _output_matching(),
        expected_codec="hevc",
        policy=policy,
        container=infer_container(Path("out.mkv")),
    )
    assert checks.codec_match
    assert checks.dimensions_match
    assert checks.bit_depth_match
    assert checks.fps_match
    assert checks.duration_ok
    assert checks.stream_counts_ok
    assert checks.chapters_ok
    assert checks.color_metadata_ok
    assert checks.failures == []


def test_validate_output_info_detects_mismatches() -> None:
    info = _media()
    policy = build_stream_policy(info, infer_container(Path("out.mkv")), default_config())
    bad = _output_matching(
        codec_name="h264",
        width=640,
        pix_fmt="yuv420p10le",
        bit_depth=10,
        fps=25.0,
        color_space="bt2020nc",
    )
    bad.duration = 20.0
    bad.audio_streams = []
    checks = validate_output_info(
        info,
        bad,
        expected_codec="hevc",
        policy=policy,
        container=infer_container(Path("out.mkv")),
    )
    codes = {failure["code"] for failure in checks.failures}
    assert "output_codec_mismatch" in codes
    assert "output_dimension_mismatch" in codes
    assert "output_stream_missing" in codes
    assert "output_duration_mismatch" in codes
    assert "color_metadata_changed" in codes
    assert checks.failures
    assert not checks.codec_match and not checks.stream_counts_ok


def test_validate_output_info_accepts_autorotated_output_for_rotated_input() -> None:
    """输入带 90° 旋转元数据，输出已自动旋转为有效显示尺寸时应通过校验。"""
    info = _media()
    video = info.primary_video
    assert video is not None
    video.width = 160
    video.height = 120
    video.rotation = 90.0
    policy = build_stream_policy(info, infer_container(Path("out.mkv")), default_config())
    rotated_output = _output_matching(width=120, height=160)
    checks = validate_output_info(
        info,
        rotated_output,
        expected_codec="hevc",
        policy=policy,
        container=infer_container(Path("out.mkv")),
    )
    assert checks.dimensions_match
    assert checks.display_width_match
    assert checks.failures == []

    # 输出仍保持未旋转编码尺寸（旧 bug 行为）必须被判定为尺寸不一致
    unrotated_output = _output_matching(width=160, height=120)
    bad_checks = validate_output_info(
        info,
        unrotated_output,
        expected_codec="hevc",
        policy=policy,
        container=infer_container(Path("out.mkv")),
    )
    assert not bad_checks.dimensions_match
    assert any(f["code"] == "output_dimension_mismatch" for f in bad_checks.failures)


def test_commit_output_no_overwrite_preserves_existing(tmp_path: Path) -> None:
    temp = tmp_path / "movie.partial.t.mkv"
    final = tmp_path / "movie.mkv"
    temp.write_bytes(b"new-valid")
    final.write_bytes(b"old-good")
    with pytest.raises(OutputError) as exc:
        commit_output(temp, final, overwrite=False, task_id="t")
    assert exc.value.code == "output_exists"
    assert final.read_bytes() == b"old-good"
    assert temp.read_bytes() == b"new-valid"


def test_commit_output_overwrite_backs_up_then_replaces(tmp_path: Path) -> None:
    temp = tmp_path / "movie.partial.t.mkv"
    final = tmp_path / "movie.mkv"
    temp.write_bytes(b"new-valid")
    final.write_bytes(b"old-good")
    result = commit_output(temp, final, overwrite=True, task_id="t")
    assert result["committed"] is True
    assert result["replaced_existing"] is True
    assert final.read_bytes() == b"new-valid"
    assert not temp.exists()
    assert not list(tmp_path.glob("*.backup.*"))


def test_isolate_temp_file_keep_and_remove(tmp_path: Path) -> None:
    temp = tmp_path / "movie.partial.t.mkv"
    temp.write_bytes(b"partial")
    isolated = isolate_temp_file(temp, "t", keep=True)
    assert isolated is not None and Path(isolated).exists()
    assert not temp.exists()
    temp2 = tmp_path / "movie2.partial.t.mkv"
    temp2.write_bytes(b"partial")
    assert isolate_temp_file(temp2, "t", keep=False) is None
    assert not temp2.exists()


def test_default_config_stream_policy_flags() -> None:
    cfg: AppConfig = default_config()
    assert cfg.streams.unsupported_stream_policy == "fail"
    assert cfg.verification.full_vmaf is False
