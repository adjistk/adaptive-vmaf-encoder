"""生成固定测试素材集（全部由 FFmpeg lavfi 合成，无第三方版权内容）。

用法：
    python scripts/generate_test_assets.py [--ffmpeg ffmpeg] [--ffprobe ffprobe] [--output tests/assets/media]

脚本会在输出目录生成本文件、`manifest.json` 与 `SHA256SUMS`；随后可运行
`python -m pytest tests/unit/test_assets.py` 校验清单与哈希。
不同 FFmpeg 版本/构建生成的码流字节可能不同，重新生成后需同步更新清单与文档。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ASSETS: list[dict[str, str]] = [
    {
        "file": "sdr_h264_avc.mkv",
        "kind": "8-bit SDR H.264 input",
        "description": "8-bit SDR H.264 (AVC) 单视频流，Matroska 容器，含 title metadata。",
    },
    {
        "file": "sdr_hevc.mp4",
        "kind": "8-bit SDR HEVC input",
        "description": "8-bit SDR HEVC (libx265) + AAC 音频，MP4 容器。",
    },
    {
        "file": "hevc_10bit_sdr.mkv",
        "kind": "10-bit HEVC SDR input",
        "description": "10-bit HEVC SDR（yuv420p10le，BT.709 色彩标记）输入，用于验证不自动降 8-bit。",
    },
    {
        "file": "vfr_h264.mp4",
        "kind": "VFR input",
        "description": "通过不规则帧间隔时间戳构造的变帧率 H.264 MP4 输入（avg_frame_rate != r_frame_rate）。",
    },
    {
        "file": "多音轨 字幕 章节.mkv",
        "kind": "multi-audio / subtitle / chapters / Unicode+space filename",
        "description": "双 AAC 音轨 + SRT 字幕 + 两章章节 + metadata，文件名含中文与空格。",
    },
    {
        "file": "short_2s.mp4",
        "kind": "shorter than default sampling window",
        "description": "2 秒视频（短于默认 5 秒抽样窗口），H.264 + AAC。",
    },
    {
        "file": "rotated_90_h264.mp4",
        "kind": "rotated metadata input (display matrix 90 degrees)",
        "description": "带 Display Matrix 旋转 90° 元数据的 H.264 MP4（编码尺寸 320x240，有效显示 240x320），用于验证全流程自动旋转与有效分辨率校验。",
    },
    {
        "file": "incompatible_bgr24.avi",
        "kind": "unsupported pixel format input",
        "description": "bgr24 rawvideo 输入，用于验证 VMAF 像素格式不兼容时明确拒绝而非自动降位深/转换。",
    },
    {
        "file": "corrupt_not_media.mkv",
        "kind": "decode/probe failure input",
        "description": "非媒体文本内容伪装为 .mkv，用于验证失败隔离与结构化错误。",
    },
    {
        "file": "truncated_decode_fail.mkv",
        "kind": "decode failure input",
        "description": "合法 H.264 Matroska 被截断后的文件，用于验证解码/探测失败路径。",
    },
]


def _run(cmd: list[str]) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise SystemExit(f"命令失败（{result.returncode}）：{' '.join(cmd)}\n{result.stderr[-4000:]}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _probe(ffprobe: str, path: Path) -> dict:
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_chapters",
            "-show_entries",
            "format=format_name,duration,size:stream=index,codec_type,codec_name,pix_fmt,width,height,"
            "r_frame_rate,avg_frame_rate,channels,sample_rate:stream_tags=language,title:format_tags=title",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        err = result.stderr[-500:]
        for absolute in (str(path.resolve()), str(path.absolute())):
            err = err.replace(absolute, path.name)
        err = err.replace(str(path.parent.resolve()), "<assets>")
        return {"probe_error": err}
    return json.loads(result.stdout)


def generate(ffmpeg: str, ffprobe: str, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    base = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]

    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=5",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-metadata",
            "title=AVENC SDR H.264 Test Asset",
            str(out_dir / "sdr_h264_avc.mkv"),
        ]
    )
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=30:duration=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=5",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "log-level=error",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_dir / "sdr_hevc.mp4"),
        ]
    )
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=4",
            "-an",
            "-c:v",
            "libx265",
            "-preset",
            "ultrafast",
            "-x265-params",
            "log-level=error:colorprim=bt709:transfer=bt709:colormatrix=bt709",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p10le",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-color_range",
            "tv",
            str(out_dir / "hevc_10bit_sdr.mkv"),
        ]
    )
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=6",
            "-an",
            "-vf",
            "select='not(mod(n,4))+eq(mod(n,6),0)'",
            "-fps_mode",
            "vfr",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out_dir / "vfr_h264.mp4"),
        ]
    )
    srt = out_dir / "_asset_sub.srt"
    srt.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nAsset subtitle one 测试\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\nAsset subtitle two\n",
        encoding="utf-8",
    )
    chapters = out_dir / "_asset_ffmeta.txt"
    chapters.write_text(
        ";FFMETADATA1\n"
        "title=AVENC Multi-stream 多音轨 测试\n"
        "comment=Synthetic asset generated by FFmpeg lavfi\n\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=2000\ntitle=Chapter 1 章节一\n\n"
        "[CHAPTER]\nTIMEBASE=1/1000\nSTART=2000\nEND=4000\ntitle=Chapter 2 章节二\n",
        encoding="utf-8",
    )
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:sample_rate=48000:duration=4",
            "-i",
            str(srt),
            "-i",
            str(chapters),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-map",
            "2:a:0",
            "-map",
            "3:s:0",
            "-map_metadata",
            "4",
            "-map_chapters",
            "4",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-c:s",
            "srt",
            "-metadata:s:a:0",
            "language=eng",
            "-metadata:s:a:1",
            "language=chi",
            "-metadata:s:s:0",
            "language=eng",
            "-shortest",
            str(out_dir / "多音轨 字幕 章节.mkv"),
        ]
    )
    srt.unlink(missing_ok=True)
    chapters.unlink(missing_ok=True)
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out_dir / "short_2s.mp4"),
        ]
    )
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=64x64:rate=30:duration=2",
            "-an",
            "-c:v",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            str(out_dir / "incompatible_bgr24.avi"),
        ]
    )
    tmp_rotate_source = out_dir / "_rotate_source.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=30:duration=3",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(tmp_rotate_source),
        ]
    )
    _run(
        [
            *base,
            "-display_rotation",
            "90",
            "-i",
            str(tmp_rotate_source),
            "-c",
            "copy",
            str(out_dir / "rotated_90_h264.mp4"),
        ]
    )
    tmp_rotate_source.unlink(missing_ok=True)
    (out_dir / "corrupt_not_media.mkv").write_bytes(b"AVENC corrupt test asset: not a valid media file\n" * 8)
    tmp_decodable = out_dir / "_truncate_source.mkv"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x120:rate=30:duration=3",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            str(tmp_decodable),
        ]
    )
    raw = tmp_decodable.read_bytes()
    (out_dir / "truncated_decode_fail.mkv").write_bytes(raw[: max(256, len(raw) // 8)])
    tmp_decodable.unlink(missing_ok=True)

    manifest_assets: list[dict] = []
    sums: list[str] = []
    for asset in ASSETS:
        path = out_dir / asset["file"]
        if not path.exists():
            raise SystemExit(f"素材缺失：{path}")
        digest = _sha256(path)
        sums.append(f"{digest}  {asset['file']}")
        manifest_assets.append(
            {
                "file": asset["file"],
                "kind": asset["kind"],
                "description": asset["description"],
                "source": "FFmpeg lavfi synthetic (testsrc/testsrc2 + sine), generated by scripts/generate_test_assets.py",
                "license": "Project-internal synthetic asset; no third-party content",
                "sha256": digest,
                "size_bytes": path.stat().st_size,
                "probe": _probe(ffprobe, path),
            }
        )
    manifest = {
        "schema_version": 1,
        "generator": "scripts/generate_test_assets.py",
        "ffmpeg_version": subprocess.run(
            [ffmpeg, "-version"], capture_output=True, text=True, timeout=60
        ).stdout.splitlines()[0],
        "assets": manifest_assets,
    }
    out_dir.joinpath("manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    out_dir.joinpath("SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    parser.add_argument("--ffprobe", default=shutil.which("ffprobe") or "ffprobe")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "tests" / "assets" / "media",
    )
    args = parser.parse_args()
    generate(args.ffmpeg, args.ffprobe, args.output)
    print(f"已生成 {len(ASSETS)} 个测试素材到 {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
