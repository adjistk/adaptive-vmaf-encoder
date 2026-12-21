from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from avenc.errors import ConfigError
from avenc.models.encode_config import (
    AppConfig,
    NvencAv1Config,
    NvencHevcConfig,
    load_config,
    load_config_file,
)


def test_default_config_matches_blueprint(config: AppConfig) -> None:
    assert config.quality.target_vmaf == 95.0
    assert config.quality.tolerance == 0.3
    assert config.quality.p5_minimum == 90.0
    assert config.quality.p1_minimum is None
    assert config.sampling.segment_duration == 5
    assert config.sampling.initial_subsample == 2
    assert config.sampling.expanded_subsample == 1
    assert config.sampling.verification_segments == 10
    assert config.sampling.expanded_segments == 40
    assert config.sampling.min_segment_gap == 10
    assert config.search.max_attempts == 8
    assert config.search.allow_best_effort is False
    assert config.vmaf.model == "version=vmaf_v0.6.1"
    assert config.vmaf.windows_default_backend == "cuda"
    assert config.vmaf.macos_default_backend == "cpu"
    assert config.vmaf.allow_explicit_cpu_on_windows is True
    assert config.vmaf.allow_implicit_pixel_depth_conversion is False
    assert config.nvidia.hevc.encoder == "hevc_nvenc"
    assert config.nvidia.hevc.initial_cq == 24
    assert config.nvidia.hevc.min_cq == 10
    assert config.nvidia.hevc.max_cq == 45
    assert config.nvidia.av1.encoder == "av1_nvenc"
    assert config.nvidia.av1.initial_cq == 30
    assert config.nvidia.av1.min_cq == 10
    assert config.nvidia.av1.max_cq == 55
    assert config.apple_silicon.hevc.initial_quality == 60
    assert config.apple_silicon.hevc.min_quality == 30
    assert config.apple_silicon.hevc.max_quality == 90
    assert config.apple_silicon.hevc.tag_mp4 == "hvc1"
    assert config.verification.full_vmaf is False
    assert config.verification.decode_check_positions == [0.0, 0.5, 0.95]
    assert config.execution.default_workers == 1
    assert config.execution.gpu_tasks_per_device == 1
    assert config.execution.gpu_lock_timeout_seconds == 3600.0
    assert config.execution.overwrite is False
    assert config.storage.keep_failed_temp is True


def test_example_yaml_is_valid_and_matches_defaults() -> None:
    example = Path(__file__).resolve().parents[2] / "config.example.yaml"
    loaded = load_config_file(example)
    assert loaded == AppConfig()


def test_invalid_yaml_types_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"quality": {"target_vmaf": 120}}), encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config_file(bad)
    assert "quality.target_vmaf" in excinfo.value.message


def test_unknown_field_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"quality": {"unknown_field": 1}}), encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config_file(bad)


def test_full_vmaf_rejected() -> None:
    with pytest.raises(ValidationError) as excinfo:
        AppConfig.model_validate({"verification": {"full_vmaf": True}})
    assert "full_vmaf" in str(excinfo.value)


def test_expanded_segments_range() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"sampling": {"expanded_segments": 20}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"sampling": {"expanded_segments": 60}})
    assert AppConfig.model_validate({"sampling": {"expanded_segments": 30}}).sampling.expanded_segments == 30
    assert AppConfig.model_validate({"sampling": {"expanded_segments": 50}}).sampling.expanded_segments == 50


def test_config_bounds_validation() -> None:
    with pytest.raises(ValidationError):
        NvencHevcConfig(min_cq=30, initial_cq=24, max_cq=45)
    with pytest.raises(ValidationError):
        NvencHevcConfig(min_cq=10, initial_cq=24, max_cq=52)
    with pytest.raises(ValidationError):
        NvencAv1Config(min_cq=10, initial_cq=70, max_cq=55)
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"sampling": {"deterministic": False}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"vmaf": {"windows_default_backend": "metal"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"verification": {"decode_check_positions": [0.0, 1.2]}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"platform": {"auto_detect": False}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"vmaf": {"log_format": "xml"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"apple_silicon": {"acceleration": {"libvmaf_cpu": False}}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"apple_silicon": {"acceleration": {"videotoolbox_scale": True}}})
    assert AppConfig.model_validate({"apple_silicon": {"acceleration": {"videotoolbox_scale": False}}}).apple_silicon.acceleration.videotoolbox_scale is False
    assert AppConfig.model_validate({"vmaf": {"log_format": "json"}}).vmaf.log_format == "json"


def test_missing_config_file_raises_config_not_found(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_config_file(tmp_path / "missing.yaml")
    assert excinfo.value.code == "config_not_found"


def test_malformed_yaml_raises_config_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("quality: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config_file(bad)
    assert excinfo.value.code == "config_invalid"


def test_load_config_explicit_and_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AVENC_CONFIG", raising=False)
    assert load_config() == AppConfig()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"quality": {"target_vmaf": 97.0}}), encoding="utf-8")
    assert load_config().quality.target_vmaf == 97.0
    assert load_config(explicit=cfg).quality.target_vmaf == 97.0


def test_config_hash_changes_with_content() -> None:
    base = AppConfig()
    modified = AppConfig.model_validate({"quality": {"target_vmaf": 96.0}})
    assert base.config_hash() != modified.config_hash()
    assert base.config_hash() == AppConfig().config_hash()
    assert len(base.config_hash()) == 64
