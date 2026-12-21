# macOS Apple Silicon 使用说明

本文只补充 **macOS ARM64（Apple Silicon）** 的平台专属内容：环境准备、`doctor` 预期结果、VideoToolbox 注意事项与实机验收。

通用安装步骤、全部命令、质量流程与故障排查见主文档 [README.md](README.md)。

> **验证状态**：已在真实 macOS Apple Silicon 实机验证（2026-12-22，Darwin arm64，Python 3.12.13，Homebrew FFmpeg 9.0.2）：`avenc doctor` 总体状态 `ok`（退出码 0），`tests/unit` 170 passed，`tests/integration` 36 passed，`tests/hardware/test_videotoolbox.py` 2 passed（NVENC/CUDA 用例按平台跳过）。验证环境与结果记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

## 1. 平台与技术路线

- 编码器：`hevc_videotoolbox`，使用 QScale 质量模式（`-q:v`，范围 30～90，初始 60，数值越大质量越高）。
- VMAF 后端：CPU `libvmaf`（`--vmaf-backend cpu`）。
- 不使用、也不支持 NVIDIA/CUDA。

## 2. 前置条件

1. **Apple Silicon Mac**（M1/M2/M3/M4 等，ARM64）；不支持仅 x86_64 运行环境。
2. **Python 3.11+**（ARM64 原生）：可用 `brew install python@3.12`，或从 python.org 安装。
3. **FFmpeg / FFprobe**：需包含 `hevc_videotoolbox` 与 `libvmaf`：

```bash
brew install ffmpeg
ffmpeg -hide_banner -encoders | grep hevc_videotoolbox
ffmpeg -hide_banner -filters | grep libvmaf
```

4. FFmpeg 不在 `PATH` 时，设置环境变量：

```bash
export AVENC_FFMPEG="$(which ffmpeg)"
export AVENC_FFPROBE="$(which ffprobe)"
```

## 3. 安装

```bash
cd adaptive-vmaf-encoder
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
avenc --help
```

## 4. 环境诊断

```bash
avenc doctor
avenc doctor --json | tee doctor_macos.json
```

预期结果：

- `environment.platform_type == "macos_apple_silicon"`；
- `videotoolbox.encoder_present == true`；
- `videotoolbox.qscale_option_detected == true`；
- `videotoolbox.libvmaf_cpu_available == true`；
- `encoders.hevc_videotoolbox.available == true`（真实短片段 smoke test 通过）；
- `evaluators.cpu.available == true`（真实 libvmaf smoke test 通过）；
- `evaluators.cuda.available == false`（macOS 预期不支持）；
- 以上全部满足时 `status == "ok"`、退出码 `0`。

若真实 `-q:v 60` 编码 smoke test 表明不支持 QScale，会返回 `videotoolbox_quality_mode_unavailable`，**不会静默改用码率控制**（`-q:v` 是 FFmpeg CLI 通用逐流选项，不作为编码器 AVOption 出现在 `-h encoder=hevc_videotoolbox` 中）。若 FFmpeg 缺少 `libvmaf`，会明确返回 `vmaf_cpu_unavailable`（退出码 4）。

## 5. 常用命令

```bash
# 默认：hevc_videotoolbox + cpu 后端
avenc encode input.mkv --json

# 显式指定编码器与后端
avenc encode input.mkv --encoder hevc_videotoolbox --vmaf-backend cpu

# 指定输出并允许覆盖（默认绝不覆盖已有输出）
avenc encode input.mkv --output out/input.avenc.mkv --overwrite

# 预览，不编码、不创建任务
avenc encode input.mkv --dry-run --json

# 批量处理、异常导出、恢复与任务分析网页
avenc batch ./input --output ./output --recursive --json
avenc anomalies --export reports/anomalies.csv
avenc resume <task_id> --json
avenc resume --all --json
avenc report web -o avenc-tasks.html
```

## 6. macOS 平台注意事项

- **质量参数方向**：`hevc_videotoolbox` 的 QScale 数值越大质量越高，与 NVENC 的 CQ 方向相反；搜索器按编码器方向统一处理。
- **容器 tag**：MP4 / M4V / MOV 会按配置添加 `-tag:v hvc1`；MKV 等其他容器不添加。
- **像素格式**：编码器输入按显式映射表适配（如 `yuv420p → nv12`、`yuv420p10le → p010le`）；不被 CPU `libvmaf` 支持的格式会返回 `vmaf_pixel_format_unsupported`，默认不自动转换位深。
- **解码**：VMAF 评估默认会先尝试 VideoToolbox 硬件解码；失败时回退软件解码，并在结果的 `decoder` 字段中如实记录，不隐藏回退。
- **并发**：macOS 没有 CUDA 设备锁；`execution.default_workers` 默认 1，可通过 `batch --workers` 调整，同一输入/输出路径仍受路径锁保护。
- **输出容器**：仅支持 `.mkv`、`.mp4`、`.m4v`、`.mov`；不兼容字幕/附件流的处理方式与主文档一致。

## 7. 实机验收与测试

```bash
python -m ruff check src tests
python -m mypy
python -m pytest tests/unit -q
python -m pytest tests/integration -q
python -m pytest tests/hardware/test_videotoolbox.py -v
```

实测结果（macOS Apple Silicon + Homebrew FFmpeg 9.0.2，2026-12-22）：`ruff` / `mypy` 通过；`tests/unit` 170 passed；`tests/integration` 36 passed；`tests/hardware` 2 passed、5 skipped（跳过项均为需要 Windows + NVIDIA 的 NVENC/CUDA 用例）；`tests/hardware/test_videotoolbox.py` 2 passed。

`tests/hardware/test_videotoolbox.py` 会检查：

1. 平台为 macOS ARM64，且 `hevc_videotoolbox` 存在、QScale 选项可检测、CPU `libvmaf` 可用；
2. 通过真实短片段 smoke test 验证 HEVC 编码与 VMAF；
3. 生成带 `-tag:v hvc1` 的 MP4 并复核 codec 为 HEVC，同时断言 MKV 不添加 `hvc1`；
4. 断言 CUDA 评估器不可用且 `doctor` 状态为 `ok`。

若某项能力缺失，测试会跳过或明确失败并给出原因，不会伪造通过。完成实机验收后，请把结果补充到 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

## 8. macOS 常见故障

| 现象 | 处理 |
|---|---|
| `not_apple_silicon` / `unsupported_platform` | 确认运行在 Apple Silicon ARM64 原生环境：`python -c "import platform; print(platform.machine())"` 应输出 `arm64`，并使用 ARM64 Python |
| `videotoolbox_unavailable` | FFmpeg 缺少 `hevc_videotoolbox` 或平台不满足；使用 `brew install ffmpeg` 或带 VideoToolbox 的构建 |
| `videotoolbox_quality_mode_unavailable` | 当前 FFmpeg 不支持 `-q:v` / QScale；升级 FFmpeg，程序不会静默改用其他码控模式 |
| `videotoolbox_smoke_test_failed` | 查看 `doctor --json` 中 `smoke_test.details` 的 stderr |
| `vmaf_cpu_unavailable` | FFmpeg 缺少 `libvmaf` 滤镜；重新安装带 `--enable-libvmaf` 的 FFmpeg |
| `vmaf_option_unsupported` | 当前 `libvmaf` 不支持 `n_subsample` / `n_threads`；升级 FFmpeg，程序不会静默忽略抽样设置 |
| `ffmpeg_missing` / `ffprobe_missing` | 检查 `PATH`，或设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` |

其他通用现象（输出已存在、目标不可达、搜索不稳定、中断恢复、批量处理等）见 [README.md](README.md) 第 4 节。
