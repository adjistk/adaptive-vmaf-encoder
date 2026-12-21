"""配置模型（Pydantic v2）与 YAML 加载。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from avenc.errors import ConfigError

BackendName = Literal["cuda", "cpu"]
BackendPreference = Literal["auto", "cuda", "cpu"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class PlatformConfig(_StrictModel):
    auto_detect: bool = True

    @field_validator("auto_detect")
    @classmethod
    def _auto_detect_required(cls, value: bool) -> bool:
        if not value:
            raise ValueError("platform.auto_detect=false 不受支持：第一版始终自动检测平台与硬件能力")
        return value


class QualityConfig(_StrictModel):
    target_vmaf: float = Field(95.0, ge=0.0, le=100.0)
    tolerance: float = Field(0.3, gt=0.0, le=10.0)
    p5_minimum: float | None = Field(90.0, ge=0.0, le=100.0)
    p1_minimum: float | None = Field(None, ge=0.0, le=100.0)


class SamplingConfig(_StrictModel):
    segment_duration: float = Field(5.0, gt=0.5, le=60.0)
    initial_subsample: int = Field(2, ge=1, le=10)
    expanded_subsample: int = Field(1, ge=1, le=10)
    verification_segments: int = Field(10, ge=1, le=200)
    expanded_segments: int = Field(40, ge=30, le=50)
    min_segment_gap: float = Field(10.0, ge=0.0, le=600.0)
    deterministic: bool = True

    @field_validator("deterministic")
    @classmethod
    def _must_be_deterministic(cls, value: bool) -> bool:
        if not value:
            raise ValueError("第一版仅支持 deterministic=true 的确定性抽样方案")
        return value


class SearchConfig(_StrictModel):
    algorithm: Literal["bounded_binary_search"] = "bounded_binary_search"
    max_attempts: int = Field(8, ge=1, le=50)
    cache_enabled: bool = True
    allow_best_effort: bool = False
    monotonicity_tolerance: float = Field(1.0, ge=0.0, le=20.0)


class VmafConfig(_StrictModel):
    model: str = "version=vmaf_v0.6.1"
    windows_default_backend: BackendName = "cuda"
    macos_default_backend: BackendName = "cpu"
    allow_explicit_cpu_on_windows: bool = True
    allow_implicit_pixel_depth_conversion: bool = False
    threads: int = Field(0, ge=0, le=256)
    log_format: str = "json"

    @field_validator("log_format")
    @classmethod
    def _log_format_json_only(cls, value: str) -> str:
        if value != "json":
            raise ValueError("vmaf.log_format 仅支持 json（libvmaf 逐帧 JSON 日志）")
        return value

    @field_validator("model")
    @classmethod
    def _model_not_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("vmaf.model 不能为空")
        return value


class NvencHevcConfig(_StrictModel):
    encoder: Literal["hevc_nvenc"] = "hevc_nvenc"
    initial_cq: int = Field(24, ge=0, le=51)
    min_cq: int = Field(10, ge=0, le=51)
    max_cq: int = Field(45, ge=0, le=51)
    preset: str = "p7"
    tune: str = "hq"
    rc: str = "vbr"
    multipass: str = "fullres"
    spatial_aq: bool = True
    temporal_aq: bool = True
    aq_strength: int = Field(8, ge=1, le=15)
    rc_lookahead: int | None = Field(32, ge=0, le=200)

    @model_validator(mode="after")
    def _check_bounds(self) -> NvencHevcConfig:
        if not (self.min_cq < self.max_cq):
            raise ValueError("min_cq 必须小于 max_cq")
        if not (self.min_cq <= self.initial_cq <= self.max_cq):
            raise ValueError("initial_cq 必须位于 [min_cq, max_cq] 内")
        if self.max_cq > 51:
            raise ValueError("hevc_nvenc 的 CQ 上限为 51")
        return self


class NvencAv1Config(_StrictModel):
    encoder: Literal["av1_nvenc"] = "av1_nvenc"
    initial_cq: int = Field(30, ge=0, le=63)
    min_cq: int = Field(10, ge=0, le=63)
    max_cq: int = Field(55, ge=0, le=63)
    preset: str = "p7"
    tune: str = "hq"
    rc: str = "vbr"
    multipass: str = "fullres"
    spatial_aq: bool = True
    temporal_aq: bool = True
    aq_strength: int = Field(8, ge=1, le=15)
    rc_lookahead: int | None = Field(32, ge=0, le=200)

    @model_validator(mode="after")
    def _check_bounds(self) -> NvencAv1Config:
        if not (self.min_cq < self.max_cq):
            raise ValueError("min_cq 必须小于 max_cq")
        if not (self.min_cq <= self.initial_cq <= self.max_cq):
            raise ValueError("initial_cq 必须位于 [min_cq, max_cq] 内")
        if self.max_cq > 63:
            raise ValueError("av1_nvenc 的 CQ 上限为 63")
        return self


class NvidiaAccelerationConfig(_StrictModel):
    nvdec: bool = True
    libvmaf_cuda: bool = True
    scale_cuda: bool = True
    scale_npp: Literal["auto"] | bool = "auto"


class NvidiaConfig(_StrictModel):
    enabled: bool = True
    hevc: NvencHevcConfig = NvencHevcConfig()  # type: ignore[call-arg]
    av1: NvencAv1Config = NvencAv1Config()  # type: ignore[call-arg]
    acceleration: NvidiaAccelerationConfig = NvidiaAccelerationConfig()


class AppleHevcConfig(_StrictModel):
    encoder: Literal["hevc_videotoolbox"] = "hevc_videotoolbox"
    initial_quality: int = Field(60, ge=1, le=100)
    min_quality: int = Field(30, ge=1, le=100)
    max_quality: int = Field(90, ge=1, le=100)
    tag_mp4: str = "hvc1"

    @model_validator(mode="after")
    def _check_bounds(self) -> AppleHevcConfig:
        if not (self.min_quality < self.max_quality):
            raise ValueError("min_quality 必须小于 max_quality")
        if not (self.min_quality <= self.initial_quality <= self.max_quality):
            raise ValueError("initial_quality 必须位于 [min_quality, max_quality] 内")
        if not self.tag_mp4.strip():
            raise ValueError("tag_mp4 不能为空")
        return self


class AppleAccelerationConfig(_StrictModel):
    videotoolbox_decode: Literal["auto"] | bool = "auto"
    videotoolbox_scale: Literal["auto"] | bool = "auto"
    libvmaf_cpu: bool = True

    @field_validator("libvmaf_cpu")
    @classmethod
    def _libvmaf_cpu_required(cls, value: bool) -> bool:
        if not value:
            raise ValueError(
                "apple_silicon.acceleration.libvmaf_cpu=false 不受支持：macOS VMAF 仅提供 CPU libvmaf 后端"
            )
        return value

    @field_validator("videotoolbox_scale")
    @classmethod
    def _videotoolbox_scale_supported(
        cls, value: Literal["auto"] | bool
    ) -> Literal["auto"] | bool:
        if value is True:
            raise ValueError(
                "apple_silicon.acceleration.videotoolbox_scale=true 不受支持："
                "CPU libvmaf 直接消费软件帧，auto/false 表示由 FFmpeg 自动协商格式"
            )
        return value


class AppleSiliconConfig(_StrictModel):
    enabled: bool = True
    hevc: AppleHevcConfig = AppleHevcConfig()  # type: ignore[call-arg]
    acceleration: AppleAccelerationConfig = AppleAccelerationConfig()


class VerificationConfig(_StrictModel):
    mode: Literal["adaptive"] = "adaptive"
    full_vmaf: bool = False
    output_anomaly_list: bool = True
    verify_output_decode: bool = True
    decode_check_positions: list[float] = Field(default_factory=lambda: [0.0, 0.5, 0.95])
    search_verify_diff_threshold: float = Field(2.0, ge=0.0, le=50.0)
    segment_spread_threshold: float = Field(5.0, ge=0.1, le=100.0)

    @field_validator("full_vmaf")
    @classmethod
    def _no_full_vmaf(cls, value: bool) -> bool:
        if value:
            raise ValueError("第一版不支持全片 VMAF（full_vmaf 必须为 false）")
        return value

    @field_validator("decode_check_positions")
    @classmethod
    def _positions_valid(cls, value: list[float]) -> list[float]:
        if len(value) < 1:
            raise ValueError("decode_check_positions 至少包含一个位置")
        for pos in value:
            if not (0.0 <= pos <= 1.0):
                raise ValueError("decode_check_positions 每个值必须位于 [0.0, 1.0]")
        return value


def _default_report_formats() -> list[Literal["csv", "json"]]:
    return ["csv", "json"]


class StreamsConfig(_StrictModel):
    """音视频 / 字幕 / 附件 / 章节流策略。默认全部流复制（不重编码）。"""

    unsupported_stream_policy: Literal["fail", "drop"] = "fail"
    allow_dolby_vision: bool = False
    copy_chapters: bool = True
    copy_metadata: bool = True


class StorageConfig(_StrictModel):
    format: Literal["json"] = "json"
    event_format: Literal["jsonl"] = "jsonl"
    report_formats: list[Literal["csv", "json"]] = Field(default_factory=_default_report_formats)
    keep_failed_temp: bool = True

    @field_validator("report_formats")
    @classmethod
    def _report_formats_non_empty(cls, value: list[Literal["csv", "json"]]) -> list[Literal["csv", "json"]]:
        if not value:
            raise ValueError("report_formats 不能为空")
        return value


class ExecutionConfig(_StrictModel):
    default_workers: int = Field(1, ge=1, le=8)
    gpu_tasks_per_device: int = Field(1, ge=1, le=4)
    gpu_lock_timeout_seconds: float = Field(3600.0, gt=0.0)
    process_timeout_seconds: float | None = Field(None, gt=0.0)
    minimum_free_space_gb: float = Field(2.0, ge=0.0, le=10000.0)
    overwrite: bool = False


class AppConfig(_StrictModel):
    platform: PlatformConfig = PlatformConfig()
    quality: QualityConfig = QualityConfig()  # type: ignore[call-arg]
    sampling: SamplingConfig = SamplingConfig()  # type: ignore[call-arg]
    search: SearchConfig = SearchConfig()  # type: ignore[call-arg]
    vmaf: VmafConfig = VmafConfig()  # type: ignore[call-arg]
    nvidia: NvidiaConfig = NvidiaConfig()
    apple_silicon: AppleSiliconConfig = AppleSiliconConfig()
    verification: VerificationConfig = VerificationConfig()  # type: ignore[call-arg]
    streams: StreamsConfig = StreamsConfig()
    storage: StorageConfig = StorageConfig()
    execution: ExecutionConfig = ExecutionConfig()  # type: ignore[call-arg]

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def config_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


class EncodeConfig(_StrictModel):
    """单次编码调用所需的编码配置（由编排器/搜索器构造）。"""

    encoder: str
    pix_fmt: str = ""
    source_pix_fmt: str = "yuv420p"
    bit_depth: int = 8
    output_extension: str = "mkv"
    container_format: str = "matroska"
    video_only: bool = True


def default_config() -> AppConfig:
    return AppConfig()


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(item) for item in err.get("loc", ())) or "<root>"
        msg = err.get("msg", "invalid value")
        parts.append(f"{loc}: {msg}")
    return "; ".join(parts)


def load_config_file(path: Path) -> AppConfig:
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}", code="config_not_found")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}", code="config_not_found") from exc
    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置文件 YAML 解析失败：{exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层必须是 YAML 映射（mapping）")
    try:
        return AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"配置校验失败：{_format_validation_error(exc)}") from exc


def resolve_config_path(explicit: Path | None, paths: Any) -> Path | None:
    """按优先级解析配置文件：显式参数 > 环境变量 > 当前目录 config.yaml > 用户配置目录。"""
    if explicit is not None:
        return Path(explicit)
    env_config = os.environ.get("AVENC_CONFIG")
    if env_config:
        return Path(env_config)
    cwd_config = Path.cwd() / "config.yaml"
    if cwd_config.exists():
        return cwd_config
    user_config = paths.default_config_file()
    if user_config.exists():
        return user_config
    return None


def load_config(explicit: Path | None = None, paths: Any = None) -> AppConfig:
    """加载配置；未找到任何配置文件时返回内置默认配置。"""
    if explicit is not None or paths is not None:
        resolved = resolve_config_path(explicit, paths)
        if resolved is None:
            return default_config()
        return load_config_file(resolved)
    env_config = os.environ.get("AVENC_CONFIG")
    if env_config:
        return load_config_file(Path(env_config))
    cwd_config = Path.cwd() / "config.yaml"
    if cwd_config.exists():
        return load_config_file(cwd_config)
    return default_config()


def dump_config_yaml(config: AppConfig) -> str:
    data = config.model_dump(mode="python")
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
