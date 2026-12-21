"""运行环境与能力检测相关数据模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

PlatformType = Literal[
    "windows_nvidia",
    "macos_apple_silicon",
    "windows_unsupported",
    "macos_unsupported",
    "linux_unsupported",
    "other_unsupported",
]

SUPPORTED_PLATFORM_TYPES = {"windows_nvidia", "macos_apple_silicon"}


class GpuInfo(BaseModel):
    index: int = 0
    name: str
    driver_version: str | None = None
    memory_total_mb: int | None = None
    pci_bus_id: str | None = None

    def digest_fields(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "driver_version": self.driver_version,
            "memory_total_mb": self.memory_total_mb,
        }


class SmokeTestResult(BaseModel):
    ok: bool = False
    code: str = ""
    message: str = ""
    command: list[str] = Field(default_factory=list)
    elapsed_seconds: float = 0.0
    output_path: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class RuntimeEnvironment(BaseModel):
    os_name: str = ""
    sys_platform: str = ""
    machine: str = ""
    architecture: str = ""
    is_windows: bool = False
    is_macos: bool = False
    is_linux: bool = False
    is_arm64: bool = False
    is_apple_silicon: bool = False
    python_version: str = ""
    avenc_version: str = ""
    platform_type: PlatformType = "other_unsupported"

    ffmpeg_executable: str | None = None
    ffprobe_executable: str | None = None
    ffmpeg_available: bool = False
    ffprobe_available: bool = False
    ffmpeg_version: str = ""
    ffmpeg_version_line: str = ""
    ffmpeg_built_with: str = ""
    ffmpeg_configuration: str = ""
    ffmpeg_configuration_digest: str = ""
    ffmpeg_error: str = ""
    ffprobe_error: str = ""
    ffmpeg_encoders: list[str] = Field(default_factory=list)
    ffmpeg_decoders: list[str] = Field(default_factory=list)
    ffmpeg_filters: list[str] = Field(default_factory=list)
    ffmpeg_hwaccels: list[str] = Field(default_factory=list)
    ffmpeg_supports_libvmaf: bool = False
    ffmpeg_supports_libvmaf_cuda: bool = False

    gpus: list[GpuInfo] = Field(default_factory=list)
    nvidia_smi_available: bool = False
    nvidia_error: str = ""

    @property
    def supported_platform(self) -> bool:
        return self.platform_type in SUPPORTED_PLATFORM_TYPES

    @property
    def primary_gpu(self) -> GpuInfo | None:
        return self.gpus[0] if self.gpus else None

    def gpu_digest(self) -> dict[str, Any]:
        gpu = self.primary_gpu
        if gpu is None:
            return {"gpu": None, "driver": None}
        return {
            "gpu": gpu.name,
            "driver": gpu.driver_version,
            "index": gpu.index,
        }

    def summary(self) -> dict[str, Any]:
        gpu = self.primary_gpu
        return {
            "platform_type": self.platform_type,
            "supported_platform": self.supported_platform,
            "os": self.os_name,
            "machine": self.machine,
            "is_apple_silicon": self.is_apple_silicon,
            "gpu": gpu.model_dump() if gpu else None,
        }
