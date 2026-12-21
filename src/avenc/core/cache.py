"""搜索候选缓存：完整缓存键构造、读写校验与失效。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from avenc import CACHE_SCHEMA_VERSION, __version__
from avenc.errors import AvencError
from avenc.models.quality_result import CandidateResult
from avenc.paths import AppPaths
from avenc.services.fingerprint import canonical_digest, sha256_file
from avenc.services.json_store import atomic_write_json

REQUIRED_CONTEXT_KEYS = (
    "input_sha256",
    "encoder",
    "quality_value",
    "ffmpeg_version",
    "ffmpeg_configuration_digest",
    "gpu_model",
    "gpu_driver",
    "platform_type",
    "encoder_args_digest",
    "vmaf_model",
    "vmaf_model_file_hash",
    "vmaf_backend",
    "vmaf_filter_digest",
    "sample_plan_fingerprint",
    "sampling_preprocess",
    "pixel_format",
    "color_config",
    "avenc_version",
    "cache_schema_version",
)


def resolve_vmaf_model_file_hash(model: str) -> str | None:
    """若 VMAF 模型指向本地模型文件则返回其 SHA-256，内置 version= 模型返回 None。"""
    candidate = model.strip()
    if not candidate:
        return None
    if candidate.lower().startswith("path="):
        raw = candidate.split("=", 1)[1]
        # 模型选项可能以 : 分隔后续参数；优先尝试完整值，再尝试首个字段
        for piece in (raw, raw.split(":")[0]):
            path = Path(piece.strip().strip('"').strip("'"))
            if path.is_file():
                return sha256_file(path)
        return None
    path = Path(candidate.strip('"').strip("'"))
    if path.is_file():
        return sha256_file(path)
    return None


def build_cache_context(
    *,
    input_sha256: str,
    encoder: str,
    quality_value: float,
    ffmpeg_version: str,
    ffmpeg_configuration_digest: str,
    gpu_model: str | None,
    gpu_driver: str | None,
    platform_type: str,
    encoder_args_digest: str,
    vmaf_model: str,
    vmaf_model_file_hash: str | None,
    vmaf_backend: str,
    vmaf_filter_digest: str,
    sample_plan_fingerprint: str,
    sampling_preprocess: dict[str, Any],
    pixel_format: str,
    color_config: dict[str, Any],
) -> dict[str, Any]:
    """构造完整缓存上下文（蓝图 10.5 要求的全部维度）。"""
    context: dict[str, Any] = {
        "input_sha256": input_sha256,
        "encoder": encoder,
        "quality_value": quality_value,
        "ffmpeg_version": ffmpeg_version,
        "ffmpeg_configuration_digest": ffmpeg_configuration_digest,
        "gpu_model": gpu_model,
        "gpu_driver": gpu_driver,
        "platform_type": platform_type,
        "encoder_args_digest": encoder_args_digest,
        "vmaf_model": vmaf_model,
        "vmaf_model_file_hash": vmaf_model_file_hash,
        "vmaf_backend": vmaf_backend,
        "vmaf_filter_digest": vmaf_filter_digest,
        "sample_plan_fingerprint": sample_plan_fingerprint,
        "sampling_preprocess": sampling_preprocess,
        "pixel_format": pixel_format,
        "color_config": color_config,
        "avenc_version": __version__,
        "cache_schema_version": CACHE_SCHEMA_VERSION,
    }
    return context


def cache_key_from_context(context: dict[str, Any]) -> str:
    missing = [key for key in REQUIRED_CONTEXT_KEYS if key not in context]
    if missing:
        raise AvencError("cache_invalid", f"缓存上下文缺少必要字段：{', '.join(missing)}")
    return canonical_digest(context)


class CandidateCache:
    """JSON 搜索候选缓存。只有完整成功的候选才会写入。"""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    def path_for(self, cache_key: str) -> Path:
        return self.paths.cache_path(cache_key)

    def load(self, cache_key: str, context: dict[str, Any]) -> CandidateResult | None:
        path = self.path_for(cache_key)
        if not path.exists():
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("schema_version") != CACHE_SCHEMA_VERSION:
            return None
        if data.get("cache_key") != cache_key:
            return None
        stored_context = data.get("context")
        if not isinstance(stored_context, dict):
            return None
        # 关键字段必须与当前上下文完全一致，任何变化都使缓存失效
        for key in REQUIRED_CONTEXT_KEYS:
            if stored_context.get(key) != context.get(key):
                return None
        candidate_raw = data.get("candidate")
        if not isinstance(candidate_raw, dict):
            return None
        try:
            candidate = CandidateResult.model_validate(candidate_raw)
        except ValidationError:
            return None
        if candidate.sample_plan_fingerprint != context.get("sample_plan_fingerprint"):
            return None
        candidate.cached = True
        return candidate

    def store(self, cache_key: str, context: dict[str, Any], candidate: CandidateResult) -> Path:
        payload = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "cache_key": cache_key,
            "created_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "avenc_version": __version__,
            "context": context,
            "candidate": candidate.model_dump(mode="json"),
        }
        path = self.path_for(cache_key)
        atomic_write_json(path, payload)
        return path
