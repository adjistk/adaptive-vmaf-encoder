"""FFmpeg 服务：版本/构建信息、编解码器/滤镜能力查询与选项解析。"""

from __future__ import annotations

import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from avenc.errors import AvencError
from avenc.services.fingerprint import sha256_text
from avenc.services.process_runner import ProcessResult, ProcessRunner

ENV_FFMPEG = "AVENC_FFMPEG"


def resolve_ffmpeg() -> str | None:
    override = os.environ.get(ENV_FFMPEG)
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    return shutil.which("ffmpeg")


class CapabilityOption(BaseModel):
    name: str
    type: str = ""
    flags: str = ""
    description: str = ""
    default: str | None = None
    min_value: float | None = None
    max_value: float | None = None
    enum_values: dict[str, str] = Field(default_factory=dict)


class EncoderHelp(BaseModel):
    name: str
    description: str = ""
    general_capabilities: list[str] = Field(default_factory=list)
    supported_hardware_devices: list[str] = Field(default_factory=list)
    supported_pixel_formats: list[str] = Field(default_factory=list)
    options: dict[str, CapabilityOption] = Field(default_factory=dict)

    def has_option(self, name: str) -> bool:
        return name in self.options


class FilterHelp(BaseModel):
    name: str
    description: str = ""
    options: dict[str, CapabilityOption] = Field(default_factory=dict)

    def has_option(self, name: str) -> bool:
        return name in self.options


class FFmpegInfo(BaseModel):
    executable: str
    version: str
    version_line: str = ""
    built_with: str = ""
    configuration: str = ""
    configuration_digest: str = ""
    raw_version_output: str = ""


_OPTION_RE = re.compile(r"^\s*-?([A-Za-z0-9_-]+)\s+<([^>]+)>\s+([A-Za-z.]*)\s*(.*)$")
_RANGE_RE = re.compile(r"\(from\s+(-?\d+(?:\.\d+)?)\s+to\s+(-?\d+(?:\.\d+)?)\)")
_DEFAULT_RE = re.compile(r"\(default\s+([^)]*)\)")


def parse_options_block(lines: list[str]) -> dict[str, CapabilityOption]:
    """解析 ``ffmpeg -h encoder=...`` / ``-h filter=...`` 中的选项行与枚举值。"""
    options: dict[str, CapabilityOption] = {}
    current: CapabilityOption | None = None
    for line in lines:
        match = _OPTION_RE.match(line)
        if match:
            name, opt_type, flags, rest = match.groups()
            if not opt_type:
                current = None
                continue
            desc = rest.strip()
            opt = CapabilityOption(name=name, type=opt_type, flags=flags, description=desc)
            default_match = _DEFAULT_RE.search(desc)
            if default_match:
                opt.default = default_match.group(1).strip()
            range_match = _RANGE_RE.search(desc)
            if range_match:
                opt.min_value = float(range_match.group(1))
                opt.max_value = float(range_match.group(2))
            options[name] = opt
            current = opt
            continue
        # 枚举值行：`     p7              18           E..V....... slowest (best quality)`
        if current is not None:
            enum_match = re.match(r"^\s{5,}(\S+)\s+(-?\d+)\s+\S*\s*(.*)$", line)
            if enum_match:
                enum_name, enum_value, enum_desc = enum_match.groups()
                current.enum_values[enum_name] = enum_desc.strip() or enum_value
                continue
            if line.strip() == "":
                current = None
    return options


def parse_encoders_output(text: str) -> dict[str, str]:
    encoders: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^\s*([VAS][F.][S.][X.][B.][D.])\s+([A-Za-z0-9_]+)\s+(.*)$", line)
        if match:
            encoders[match.group(2)] = match.group(3).strip()
    return encoders


def parse_filters_output(text: str) -> dict[str, str]:
    filters: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^\s*([T.][S.][C.]|\.{2,3})\s+(\S+)\s+(\S+->\S+)\s+(.*)$", line)
        if match:
            filters[match.group(2)] = f"{match.group(3)} {match.group(4).strip()}"
    return filters


def parse_hwaccels_output(text: str) -> list[str]:
    hwaccels: list[str] = []
    started = False
    for line in text.splitlines():
        if "Hardware acceleration methods" in line:
            started = True
            continue
        if started and line.strip():
            hwaccels.extend(line.split())
    return hwaccels


def parse_encoder_help(name: str, text: str) -> EncoderHelp:
    help_obj = EncoderHelp(name=name)
    lines = text.splitlines()
    if lines:
        first = lines[0].strip()
        bracket = re.search(r"\[(.*)\]:?$", first)
        if bracket:
            help_obj.description = bracket.group(1)
    in_options = False
    option_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("General capabilities:"):
            help_obj.general_capabilities = stripped.split(":", 1)[1].split()
        elif stripped.startswith("Supported hardware devices:"):
            help_obj.supported_hardware_devices = list(dict.fromkeys(stripped.split(":", 1)[1].split()))
        elif stripped.startswith("Supported pixel formats:"):
            help_obj.supported_pixel_formats = stripped.split(":", 1)[1].split()
        elif "AVOptions:" in stripped or stripped == "Options:":
            in_options = True
        elif in_options:
            option_lines.append(line)
    help_obj.options = parse_options_block(option_lines)
    return help_obj


def parse_filter_help(name: str, text: str) -> FilterHelp:
    help_obj = FilterHelp(name=name)
    lines = text.splitlines()
    if lines:
        first = lines[0].strip()
        if first.startswith("Filter "):
            help_obj.description = first[len("Filter ") :].strip()
        # 第二行通常是滤镜的说明文字（如 "Calculate the VMAF between two video streams."）
        if len(lines) > 1:
            second = lines[1].strip()
            if second and not second.endswith(":") and not second.startswith("-"):
                help_obj.description = second
    in_options = False
    option_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if "AVOptions:" in stripped:
            in_options = True
            continue
        if in_options:
            if stripped.startswith("framesync AVOptions:"):
                continue
            option_lines.append(line)
    parsed = parse_options_block(option_lines)
    # 过滤掉 framesync 通用选项，仅保留滤镜自身参数
    preserved = {"log_path", "log_fmt", "pool", "n_threads", "n_subsample", "model", "feature"}
    if name == "libvmaf":
        for key in preserved:
            if key in parsed:
                help_obj.options[key] = parsed[key]
        # libvmaf_cuda 也有类似选项
        for key, value in parsed.items():
            if key not in help_obj.options and key in preserved:
                help_obj.options[key] = value
    else:
        help_obj.options = parsed
    return help_obj


class FFmpegService:
    """FFmpeg 封装与能力查询缓存。"""

    def __init__(self, runner: ProcessRunner, executable: str | None = None, *, timeout: float = 60.0) -> None:
        self.runner = runner
        self.executable = executable or resolve_ffmpeg()
        self.timeout = timeout
        self._info: FFmpegInfo | None = None
        self._encoders: dict[str, str] | None = None
        self._decoders: dict[str, str] | None = None
        self._filters: dict[str, str] | None = None
        self._hwaccels: list[str] | None = None
        self._encoder_help: dict[str, EncoderHelp | None] = {}
        self._filter_help: dict[str, FilterHelp | None] = {}
        self.cancel_event: threading.Event | None = None

    @property
    def available(self) -> bool:
        return bool(self.executable)

    def _run(self, args: list[str], *, timeout: float | None = None) -> ProcessResult:
        if not self.executable:
            raise AvencError(
                "ffmpeg_missing",
                "未找到 ffmpeg；请安装 FFmpeg 并加入 PATH，或设置环境变量 AVENC_FFMPEG",
            )
        result = self.runner.run(
            [self.executable, *args], timeout=timeout or self.timeout, cancel_event=self.cancel_event
        )
        if result.cancelled:
            raise AvencError("cancelled", f"FFmpeg 调用被取消：{' '.join(args[:4])}")
        return result

    def info(self) -> FFmpegInfo:
        if self._info is not None:
            return self._info
        result = self._run(["-hide_banner", "-version"])
        if not result.ok:
            raise AvencError(
                "ffmpeg_missing",
                "ffmpeg 无法执行",
                details={"stderr": result.stderr_tail, "exit_code": result.returncode},
            )
        lines = result.stdout.splitlines()
        version_line = lines[0] if lines else ""
        parts = version_line.split()
        version = parts[2] if len(parts) >= 3 else version_line
        built_with = ""
        configuration = ""
        for idx, line in enumerate(lines):
            if line.startswith("built with"):
                built_with = line.strip()
            elif line.startswith("configuration:"):
                configuration = line.split(":", 1)[1].strip()
            elif line.startswith("libavutil") and idx + 1 < len(lines) and not configuration:
                break
        config_parts = []
        for prefix in ("--enable-nvenc", "--enable-nvdec", "--enable-cuda", "--enable-libvmaf", "--enable-ffnvcodec", "--enable-videotoolbox", "--enable-libvmaf_cuda"):
            if prefix in configuration:
                config_parts.append(prefix)
        digest = sha256_text(f"{version}|{built_with}|{configuration}|{','.join(config_parts)}")
        self._info = FFmpegInfo(
            executable=str(self.executable),
            version=version,
            version_line=version_line,
            built_with=built_with,
            configuration=configuration,
            configuration_digest=digest,
            raw_version_output=result.stdout,
        )
        return self._info

    def list_encoders(self) -> dict[str, str]:
        if self._encoders is None:
            result = self._run(["-hide_banner", "-encoders"])
            self._encoders = parse_encoders_output(result.stdout) if result.ok else {}
        return self._encoders

    def list_decoders(self) -> dict[str, str]:
        if self._decoders is None:
            result = self._run(["-hide_banner", "-decoders"])
            self._decoders = parse_encoders_output(result.stdout) if result.ok else {}
        return self._decoders

    def list_filters(self) -> dict[str, str]:
        if self._filters is None:
            result = self._run(["-hide_banner", "-filters"])
            self._filters = parse_filters_output(result.stdout) if result.ok else {}
        return self._filters

    def list_hwaccels(self) -> list[str]:
        if self._hwaccels is None:
            result = self._run(["-hide_banner", "-hwaccels"])
            self._hwaccels = parse_hwaccels_output(result.stdout) if result.ok else []
        return self._hwaccels

    def encoder_help(self, encoder: str) -> EncoderHelp | None:
        if encoder not in self._encoder_help:
            result = self._run(["-hide_banner", "-h", f"encoder={encoder}"], timeout=30)
            if result.ok and "Encoder " in result.stdout:
                self._encoder_help[encoder] = parse_encoder_help(encoder, result.stdout)
            else:
                self._encoder_help[encoder] = None
        return self._encoder_help[encoder]

    def filter_help(self, filter_name: str) -> FilterHelp | None:
        if filter_name not in self._filter_help:
            result = self._run(["-hide_banner", "-h", f"filter={filter_name}"], timeout=30)
            if result.ok and "Filter" in result.stdout:
                self._filter_help[filter_name] = parse_filter_help(filter_name, result.stdout)
            else:
                self._filter_help[filter_name] = None
        return self._filter_help[filter_name]

    def build_base_args(self) -> list[str]:
        """所有 FFmpeg 调用共用的基础参数：禁止交互、简洁 banner、关闭统计噪声。"""
        return ["-nostdin", "-hide_banner", "-nostats"]

    def version_summary(self) -> dict[str, Any]:
        try:
            info = self.info()
        except AvencError as exc:
            return {"available": False, "error": exc.message}
        return {
            "available": True,
            "executable": info.executable,
            "version": info.version,
            "version_line": info.version_line,
            "configuration_digest": info.configuration_digest,
            "configuration": info.configuration,
        }
