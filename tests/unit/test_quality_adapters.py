from __future__ import annotations

import pytest

from avenc.encoders.base import (
    EncoderCapabilities,
    build_smoke_encoder_help,
    encode_adapter_factory,
)
from avenc.encoders.hevc_nvenc import HevcNvencAdapter
from avenc.encoders.hevc_videotoolbox import HevcVideoToolboxAdapter
from avenc.errors import AvencError
from avenc.models.encode_config import AppConfig, EncodeConfig
from avenc.models.environment import RuntimeEnvironment, SmokeTestResult

NVENC_OPTION_NAMES = [
    "preset",
    "tune",
    "rc",
    "multipass",
    "spatial-aq",
    "temporal-aq",
    "aq-strength",
    "rc-lookahead",
    "cq",
    "b",
]


def _nvenc_help() -> object:
    return build_smoke_encoder_help(dict.fromkeys(NVENC_OPTION_NAMES, ""))


def _configure_nvenc(adapter) -> object:  # type: ignore[no-untyped-def]
    help_obj = _nvenc_help()
    help_obj.supported_pixel_formats = ["yuv420p", "p010le", "yuv444p", "p016le"]
    adapter._help = help_obj
    adapter._capabilities = EncoderCapabilities(encoder=adapter.name, available=True)
    return adapter


def test_factory_supported_and_unknown(config: AppConfig) -> None:
    assert encode_adapter_factory("hevc_nvenc", config).name == "hevc_nvenc"
    assert encode_adapter_factory("av1_nvenc", config).name == "av1_nvenc"
    assert encode_adapter_factory("hevc_videotoolbox", config).name == "hevc_videotoolbox"
    with pytest.raises(AvencError) as excinfo:
        encode_adapter_factory("libx264", config)
    assert excinfo.value.code == "encoder_unsupported"


def test_nvenc_quality_direction_and_bounds(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    bounds = adapter.get_search_bounds()
    assert (bounds.param_name, bounds.min_value, bounds.max_value, bounds.initial_value) == ("cq", 10, 45, 24)
    assert bounds.higher_native_is_higher_quality is False
    # NVENC: 原生 CQ 越小质量越高 -> 统一排序坐标越大质量越高
    assert adapter.quality_order(10) > adapter.quality_order(30)
    assert adapter.quality_order(10) == -10.0
    adapter.validate_quality_parameter(10)
    adapter.validate_quality_parameter(45)
    adapter.validate_quality_parameter(24.0)
    for bad in (9, 46, 24.5, True):
        with pytest.raises(AvencError) as excinfo:
            adapter.validate_quality_parameter(bad)
        assert excinfo.value.code == "quality_parameter_out_of_bounds"


def test_av1_bounds(config: AppConfig) -> None:
    adapter = encode_adapter_factory("av1_nvenc", config)
    bounds = adapter.get_search_bounds()
    assert (bounds.min_value, bounds.max_value, bounds.initial_value) == (10, 55, 30)
    assert adapter.quality_order(10) > adapter.quality_order(50)


def test_videotoolbox_quality_direction_and_bounds(config: AppConfig) -> None:
    adapter = HevcVideoToolboxAdapter(config)
    bounds = adapter.get_search_bounds()
    assert (bounds.param_name, bounds.min_value, bounds.max_value, bounds.initial_value) == (
        "quality",
        30,
        90,
        60,
    )
    assert bounds.higher_native_is_higher_quality is True
    # VideoToolbox: 原生 QScale 越大质量越高 -> 与 NVENC 方向相反
    assert adapter.quality_order(90) > adapter.quality_order(30)
    assert adapter.quality_order(60) == 60.0
    # 数值不可直接跨编码器比较
    nvenc = HevcNvencAdapter(config)
    assert nvenc.quality_order(24) != adapter.quality_order(24)
    for bad in (29, 91, 50.5):
        with pytest.raises(AvencError):
            adapter.validate_quality_parameter(bad)


def test_nvenc_build_video_args_exact_params(config: AppConfig) -> None:
    adapter = _configure_nvenc(HevcNvencAdapter(config))
    encode_cfg = EncodeConfig(encoder="hevc_nvenc", pix_fmt="yuv420p", output_extension="mkv")
    args = adapter.build_video_args(encode_cfg, 24)
    expected = [
        "-c:v", "hevc_nvenc",
        "-preset", "p7",
        "-tune", "hq",
        "-rc", "vbr",
        "-cq", "24",
        "-b:v", "0",
        "-multipass", "fullres",
        "-spatial-aq", "1",
        "-temporal-aq", "1",
        "-aq-strength", "8",
        "-rc-lookahead", "32",
        "-pix_fmt", "yuv420p",
    ]
    assert args == expected


def test_av1_build_video_args(config: AppConfig) -> None:
    adapter = encode_adapter_factory("av1_nvenc", config)
    _configure_nvenc(adapter)
    encode_cfg = EncodeConfig(encoder="av1_nvenc", pix_fmt="p010le", output_extension="mkv")
    args = adapter.build_video_args(encode_cfg, 30)
    assert args[:2] == ["-c:v", "av1_nvenc"]
    assert args[args.index("-cq") + 1] == "30"
    assert args[args.index("-pix_fmt") + 1] == "p010le"


def test_nvenc_unsupported_option_not_silently_dropped(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    adapter._help = build_smoke_encoder_help({"preset": "", "tune": "", "rc": ""})
    encode_cfg = EncodeConfig(encoder="hevc_nvenc", pix_fmt="yuv420p")
    with pytest.raises(AvencError) as excinfo:
        adapter.build_video_args(encode_cfg, 24)
    assert excinfo.value.code == "nvenc_option_unsupported"
    assert "spatial-aq" in excinfo.value.message


def test_nvenc_invalid_enum_value(config: AppConfig) -> None:
    adapter = HevcNvencAdapter(config)
    help_obj = build_smoke_encoder_help(dict.fromkeys(NVENC_OPTION_NAMES, ""))
    from avenc.services.ffmpeg import CapabilityOption

    help_obj.options["preset"] = CapabilityOption(name="preset", type="int", enum_values={"p1": "1", "p4": "4"})
    adapter._help = help_obj
    encode_cfg = EncodeConfig(encoder="hevc_nvenc", pix_fmt="yuv420p")
    with pytest.raises(AvencError) as excinfo:
        adapter.build_video_args(encode_cfg, 24)
    assert excinfo.value.code == "nvenc_option_unsupported"


def test_videotoolbox_args_and_tag_only_for_mp4_family(config: AppConfig) -> None:
    adapter = HevcVideoToolboxAdapter(config)
    adapter._help = build_smoke_encoder_help({"q": "Constant quality"})
    mkv_cfg = EncodeConfig(encoder="hevc_videotoolbox", pix_fmt="nv12", output_extension="mkv")
    mkv_args = adapter.build_video_args(mkv_cfg, 60)
    assert mkv_args[:4] == ["-c:v", "hevc_videotoolbox", "-q:v", "60"]
    assert "-tag:v" not in mkv_args
    mp4_cfg = EncodeConfig(encoder="hevc_videotoolbox", pix_fmt="nv12", output_extension="mp4")
    mp4_args = adapter.build_video_args(mp4_cfg, 60)
    assert mp4_args[mp4_args.index("-tag:v") + 1] == "hvc1"
    mov_cfg = EncodeConfig(encoder="hevc_videotoolbox", pix_fmt="nv12", output_extension="mov")
    assert "-tag:v" in adapter.build_video_args(mov_cfg, 60)


def test_pixel_format_mapping_explicit_error(config: AppConfig) -> None:
    nvenc = HevcNvencAdapter(config)
    assert nvenc.map_pixel_format("yuv420p", ["yuv420p", "p010le"]) == "yuv420p"
    assert nvenc.map_pixel_format("yuv420p10le", ["yuv420p", "p010le"]) == "p010le"
    with pytest.raises(AvencError) as excinfo:
        nvenc.map_pixel_format("yuv422p10le", ["yuv420p", "p010le"])
    assert excinfo.value.code == "pixel_format_unsupported"
    vtb = HevcVideoToolboxAdapter(config)
    assert vtb.map_pixel_format("yuv420p", ["nv12", "p010le"]) == "nv12"
    assert vtb.map_pixel_format("yuv420p10le", ["nv12", "p010le"]) == "p010le"
    with pytest.raises(AvencError):
        vtb.map_pixel_format("yuv444p", ["nv12", "p010le"])


def test_videotoolbox_detect_requires_apple_silicon(config: AppConfig) -> None:
    adapter = HevcVideoToolboxAdapter(config)
    env = RuntimeEnvironment(
        is_windows=True,
        is_arm64=False,
        ffmpeg_available=True,
        ffmpeg_encoders=["hevc_videotoolbox"],
        platform_type="windows_nvidia",
    )
    caps = adapter.detect_capabilities(env)
    assert not caps.available
    assert caps.code == "not_apple_silicon"


def _mac_videotoolbox_env() -> RuntimeEnvironment:
    return RuntimeEnvironment(
        is_macos=True,
        is_arm64=True,
        is_apple_silicon=True,
        ffmpeg_available=True,
        ffmpeg_encoders=["hevc_videotoolbox"],
        platform_type="macos_apple_silicon",
    )


def _videotoolbox_adapter_with_smoke(config: AppConfig, smoke: SmokeTestResult) -> HevcVideoToolboxAdapter:
    class FakeFFmpeg:
        runner = None

        def encoder_help(self, name: str):  # type: ignore[no-untyped-def]
            help_obj = build_smoke_encoder_help({"allow_sw": "Allow software encoding"})
            return help_obj

    adapter = HevcVideoToolboxAdapter(config, FakeFFmpeg())  # type: ignore[arg-type]
    adapter._execute_smoke_with_cleanup = lambda runner: smoke  # type: ignore[method-assign]
    return adapter


def test_videotoolbox_no_q_avoption_but_smoke_succeeds(config: AppConfig) -> None:
    smoke = SmokeTestResult(ok=True, message="smoke test ok")
    adapter = _videotoolbox_adapter_with_smoke(config, smoke)
    caps = adapter.detect_capabilities(_mac_videotoolbox_env())
    assert caps.available
    assert caps.code == ""
    assert caps.smoke_test is smoke


def test_videotoolbox_qscale_smoke_failure_reports_specific_code(config: AppConfig) -> None:
    smoke = SmokeTestResult(
        ok=False,
        code="videotoolbox_smoke_test_failed",
        message="smoke test 失败",
        details={"stderr_tail": "-q:v qscale not available for encoder. Use -b:v bitrate instead."},
    )
    adapter = _videotoolbox_adapter_with_smoke(config, smoke)
    caps = adapter.detect_capabilities(_mac_videotoolbox_env())
    assert not caps.available
    assert caps.code == "videotoolbox_quality_mode_unavailable"
    assert caps.smoke_test is smoke


def test_videotoolbox_generic_smoke_failure_keeps_smoke_code(config: AppConfig) -> None:
    smoke = SmokeTestResult(
        ok=False,
        code="videotoolbox_smoke_test_failed",
        message="硬件编码失败",
        details={"stderr_tail": "Error while opening encoder"},
    )
    adapter = _videotoolbox_adapter_with_smoke(config, smoke)
    caps = adapter.detect_capabilities(_mac_videotoolbox_env())
    assert not caps.available
    assert caps.code == "videotoolbox_smoke_test_failed"


def test_nvenc_detect_without_gpu(config: AppConfig) -> None:
    class FakeFFmpeg:
        runner = None

        def encoder_help(self, name: str):  # type: ignore[no-untyped-def]
            return build_smoke_encoder_help({})

    adapter = HevcNvencAdapter(config, FakeFFmpeg())  # type: ignore[arg-type]
    env = RuntimeEnvironment(
        is_windows=True,
        ffmpeg_available=True,
        ffmpeg_encoders=["hevc_nvenc"],
        gpus=[],
        platform_type="windows_unsupported",
    )
    caps = adapter.detect_capabilities(env)
    assert not caps.available
    assert caps.code == "nvidia_gpu_unavailable"
