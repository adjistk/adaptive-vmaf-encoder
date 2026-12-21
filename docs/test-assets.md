# 固定测试素材集

所有素材均由 [scripts/generate_test_assets.py](../scripts/generate_test_assets.py) 使用 FFmpeg `lavfi` 合成源（`testsrc` / `testsrc2` / `sine`）生成，不包含任何第三方视频、音频或商业内容。

- **来源**：FFmpeg lavfi 合成
- **许可**：项目内部合成测试素材，无第三方版权内容
- **生成环境（快照）**：`ffmpeg version 8.1.2-full_build-www.gyan.dev Copyright (c) 2000-2026 the FFmpeg developers`
- **位置**：`tests/assets/media/`
- **清单与校验**：`tests/assets/media/manifest.json`、`tests/assets/media/SHA256SUMS`

> 说明：不同 FFmpeg 版本或构建生成的码流字节可能不同；仓库中提交的是固定快照，其 SHA-256 记录在下表与 `SHA256SUMS` 中。若重新运行生成脚本，请同步更新清单与本文档。测试中的多数集成用例仍会按需动态生成小素材，以便在不同环境可用。

## 素材清单

| 文件 | 覆盖类型 | 格式 / 时长 | 视频流 | 音频 / 字幕 / 章节 / metadata | 大小 (bytes) | SHA-256 |
|---|---|---|---|---|---|---|
| `sdr_h264_avc.mkv` | 8-bit SDR H.264 输入 | Matroska / 5.000s | h264, yuv420p, 160x120, 30/1 fps | `title=AVENC SDR H.264 Test Asset` | 133010 | `fc01fef191ff3502295cf8151cb23afb1927a6a8f686c258bc21f10df3866471` |
| `sdr_hevc.mp4` | 8-bit SDR HEVC 输入 | MP4 / 5.000s | hevc, yuv420p, 160x120, 30/1 fps | AAC und | 90965 | `3a92adc5d1216f07ea8d726288f406669e86c9da3952ca14b50e7f12ecf5c55d` |
| `hevc_10bit_sdr.mkv` | 10-bit HEVC SDR 输入 | Matroska / 4.000s | hevc, yuv420p10le, 160x120, 30/1 fps | 无 | 163740 | `8285f463bff21ffe111925064cd861bfd8196a1b351ec137ef38515b82d1026d` |
| `vfr_h264.mp4` | VFR 输入 | MP4 / 5.900s | h264, yuv420p, 160x120, 15/1 fps（avg 1800/179） | 无 | 76365 | `8159b2d12d00fd2dbb26c467ec4c10bb00b2f1ee47784ec782c868ffd3bd855b` |
| `多音轨 字幕 章节.mkv` | 多音轨 + 字幕 + 章节 + metadata + 文件名含中文/空格 | Matroska / 4.021s | h264, yuv420p, 160x120, 30/1 fps | AAC eng；AAC chi；subrip eng；2 个章节；`title=AVENC Multi-stream 多音轨 测试` | 207607 | `5733a13f6f75807545f7ae7cbc4534b183372db05ddcb2a04a7a3850a95833a2` |
| `short_2s.mp4` | 短于默认抽样窗口（<5s） | MP4 / 2.000s | h264, yuv420p, 160x120, 30/1 fps | AAC und | 77164 | `6a7c03ab9e1342781a541e3a169c0f5dc697508ae7f4094bd02012c3566167e5` |
| `rotated_90_h264.mp4` | 带 90° 旋转元数据（Display Matrix），验证全流程自动旋转与有效分辨率校验 | MP4 / 3.000s | h264, yuv420p, 320x240（有效显示 240x320）, 30/1 fps | 无 | 141572 | `41608fdc047410f4d0e2cda18bcc2872ac7a2ca4efa97d1f3eafb3547dcdd67e` |
| `incompatible_bgr24.avi` | 不支持像素格式（VMAF 明确拒绝） | AVI / 2.000s | rawvideo, bgr24, 64x64, 30/1 fps | 无 | 744482 | `8ca929fc097f5bb9780339ada3a064192d47326c12e7689257f7ec7a7350e5d0` |
| `corrupt_not_media.mkv` | 探测 / 解码失败（非媒体内容） | 非媒体 / — / — | — | — | 392 | `5ef33da35ffdf1614fac3e5572fd7979a6ca7c6450391a42d04eebea3abcc3ee` |
| `truncated_decode_fail.mkv` | 解码失败（合法 Matroska 被截断） | Matroska / 3.000s | h264, yuv420p, 160x120, 30/1 fps | 无 | 7148 | `43412f295e0fd5af262967bf19dc12e1581224489653600e6a43315cf547d09e` |

## 校验与复现

```bash
# 校验快照哈希与清单（不依赖 FFmpeg）
python -m pytest tests/unit/test_assets.py

# 使用真实 FFmpeg/FFprobe 校验素材属性、VFR 识别、解码失败与 bgr24 拒绝
python -m pytest tests/integration/test_assets_real.py

# 重新生成（需要相同或兼容的 FFmpeg 构建；会更新 manifest.json / SHA256SUMS）
python scripts/generate_test_assets.py
```

`manifest.json` 为每个素材记录：`file`、`kind`、`description`、`source`、`license`、`sha256`、`size_bytes` 以及 FFprobe 探测结果（流、时长、帧率、章节、tag）。
