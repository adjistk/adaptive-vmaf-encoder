from __future__ import annotations

import hashlib
import json
from pathlib import Path

ASSET_DIR = Path(__file__).resolve().parents[1] / "assets" / "media"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_asset_manifest_and_hashes() -> None:
    manifest_path = ASSET_DIR / "manifest.json"
    sums_path = ASSET_DIR / "SHA256SUMS"
    assert manifest_path.exists() and sums_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assets = manifest["assets"]
    names = [a["file"] for a in assets]
    # 覆盖蓝图 17.4 要求的固定测试素材类型
    required = {
        "sdr_h264_avc.mkv",
        "sdr_hevc.mp4",
        "hevc_10bit_sdr.mkv",
        "vfr_h264.mp4",
        "多音轨 字幕 章节.mkv",
        "short_2s.mp4",
        "rotated_90_h264.mp4",
        "incompatible_bgr24.avi",
        "corrupt_not_media.mkv",
        "truncated_decode_fail.mkv",
    }
    assert required <= set(names)
    sums_lines = [line for line in sums_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(sums_lines) == len(names)
    for line in sums_lines:
        digest, filename = line.split("  ", 1)
        path = ASSET_DIR / filename
        assert path.exists(), filename
        assert _sha256(path) == digest, filename
    for asset in assets:
        path = ASSET_DIR / asset["file"]
        assert path.stat().st_size == asset["size_bytes"]
        assert _sha256(path) == asset["sha256"]
        assert asset["source"] and asset["license"]
        assert "lavfi" in asset["source"]
        assert "no third-party" in asset["license"].lower()
    # Unicode/空格 文件名与多流/章节/双音轨/字幕信息记录在清单探测结果中
    multi = next(a for a in assets if a["file"] == "多音轨 字幕 章节.mkv")
    probe = multi["probe"]
    codecs = [(s["codec_type"], s["codec_name"]) for s in probe["streams"]]
    assert ("video", "h264") in codecs
    assert codecs.count(("audio", "aac")) == 2
    assert ("subtitle", "subrip") in codecs
    assert len(probe["chapters"]) == 2
    vfr = next(a for a in assets if a["file"] == "vfr_h264.mp4")
    vstream = next(s for s in vfr["probe"]["streams"] if s["codec_type"] == "video")
    assert vstream["r_frame_rate"] != vstream["avg_frame_rate"]
    ten_bit = next(a for a in assets if a["file"] == "hevc_10bit_sdr.mkv")
    tstream = next(s for s in ten_bit["probe"]["streams"] if s["codec_type"] == "video")
    assert tstream["pix_fmt"] == "yuv420p10le"
    corrupt = next(a for a in assets if a["file"] == "corrupt_not_media.mkv")
    assert "probe_error" in corrupt["probe"]
