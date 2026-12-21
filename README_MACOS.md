# macOS Apple Silicon 安装与使用

适用于 macOS ARM64（Apple Silicon）。该平台使用 **HEVC VideoToolbox** 编码器（`hevc_videotoolbox`，QScale 质量模式 `-q:v`，范围 30～90）与 **CPU libvmaf** 质量评估后端；不使用、也不假装支持 NVIDIA/CUDA。

> **验证状态说明**：本仓库的验证环境为 Windows + NVIDIA，**macOS Apple Silicon 路径未在真实 Mac 上运行（状态 `not_run`）**。相关代码、能力检测（含 QScale 选项检查）、smoke test、真实输出测试入口和文档已就绪；请在目标 Mac 上按下方步骤运行 `avenc doctor` 与 `tests/hardware/test_videotoolbox.py` 完成实机验收。

## 1. 前置条件

1. **Apple Silicon Mac**（M1/M2/M3/M4 等，ARM64；不支持仅 x86_64 运行环境）。
2. **Python 3.11+**（ARM64 原生；可用 `brew install python@3.12` 或 python.org 安装）。
3. **FFmpeg / FFprobe**：需要包含 `hevc_videotoolbox` 与 `libvmaf` 滤镜的构建：
   ```bash
   brew install ffmpeg
   ffmpeg -hide_banner -encoders | grep hevc_videotoolbox
   ffmpeg -hide_banner -filters | grep libvmaf
   ```
   如未加入 PATH，可设置：
   ```bash
   export AVENC_FFMPEG="$(which ffmpeg)"
   export AVENC_FFPROBE="$(which ffprobe)"
   ```
4. 不需要也不应设置 CUDA；macOS 上 CUDA VMAF 用例会自动跳过并记录 `not_run`。

## 2. 安装项目

```bash
cd adaptive-vmaf-encoder
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
avenc --help
```

## 3. 环境诊断

```bash
avenc doctor
avenc doctor --json | tee doctor_macos.json
```

预期要点：
- `environment.platform_type == "macos_apple_silicon"`（ARM64）；
- `videotoolbox.encoder_present == true`；
- `videotoolbox.qscale_option_detected == true`（若为 false，编码器质量模式不可用，程序会返回 `videotoolbox_quality_mode_unavailable`，**不会静默改用比特率等其他码控模式**）；
- `videotoolbox.libvmaf_cpu_available == true`；
- `encoders.hevc_videotoolbox.available == true`（真实 2 秒短片段 smoke test 通过）；
- `evaluators.cpu.available == true`（真实 libvmaf smoke test 通过）；
- `evaluators.cuda.available == false`（macOS 预期不支持）；
- 全部满足时 `status == "ok"`、退出码 0。

若 FFmpeg 缺少 `libvmaf`，会明确返回 `vmaf_cpu_unavailable`（退出码 4），不会产生伪造分数。

## 4. 编码

```bash
# 默认：macOS 默认 VMAF 后端为 CPU；自动选择 hevc_videotoolbox
avenc encode input.mkv --json

# 显式指定编码器与后端
avenc encode input.mkv --encoder hevc_videotoolbox --vmaf-backend cpu

# 指定输出（默认绝不覆盖已有输出）
avenc encode input.mkv --output out/input.avenc.mkv --overwrite

# 预览（不编码、不创建输出、不改变任务状态）
avenc encode input.mkv --dry-run --json

# 批量
avenc batch ./input --output ./output --recursive --json

# 查看/导出异常
avenc anomalies --export reports/anomalies.csv

# 恢复中断任务
avenc resume <task_id> --json
avenc resume --all --json
```

说明：
- **质量参数方向**：`hevc_videotoolbox` 使用 QScale（数值越大质量越高，范围 30～90，初始 60），与 NVENC 的 CQ 方向相反；搜索器已按编码器方向适配。
- **容器 tag**：对 MP4/MOV 容器按容器要求设置 `-tag:v hvc1`；对 MKV 等其他容器不无条件添加该 tag。
- **像素格式**：按编码器支持的像素格式映射；CPU libvmaf 支持的 8/10-bit 4:2:0 等格式直接评估；不兼容格式明确返回 `vmaf_pixel_format_unsupported`。
- **解码**：macOS 上可能尝试 VideoToolbox 硬件解码；若失败会回退软件解码并在 VMAF 结果中记录 `decoder` 字段，不会隐藏回退。
- **M 系列 GPU 并发**：没有 CUDA 设备锁；`execution.default_workers` 默认 1，可按需通过 `batch --workers` 调整。

## 5. 运行测试与实机验收

```bash
python -m ruff check src tests
python -m mypy
python -m pytest tests/unit -q
python -m pytest tests/integration -q
python -m pytest tests/hardware/test_videotoolbox.py -v
```

`tests/hardware/test_videotoolbox.py` 会：
1. 校验平台为 macOS ARM64 且 `hevc_videotoolbox` 存在、QScale 选项被检测到、CPU libvmaf 可用；
2. 通过真实 2 秒 short smoke test 验证编码与 VMAF；
3. 使用适配器生成真实 MP4（带 `-tag:v hvc1`）并复核 codec 为 HEVC，同时断言 MKV 容器不添加 `hvc1` tag；
4. 断言 CUDA 评估器不可用且 `doctor` 状态 `ok`。

若某项能力缺失，测试会跳过并给出明确原因（`not_run`），不会伪造通过。

## 6. 故障排查

| 现象 | 原因与处理 |
|---|---|
| `not_apple_silicon` / `unsupported_platform` | 确认在 Apple Silicon ARM64 的原生 Python 上运行（`python -c "import platform;print(platform.machine())"` 应为 `arm64`） |
| `videotoolbox_unavailable` | FFmpeg 构建缺少 `hevc_videotoolbox` 或平台不满足；使用 `brew install ffmpeg` 或带 VideoToolbox 的构建 |
| `videotoolbox_quality_mode_unavailable` | 当前 `hevc_videotoolbox` 不暴露 `-q:v`/QScale；升级 FFmpeg；程序不会静默改用其他质量模式 |
| `videotoolbox_smoke_test_failed` | 真实短片段编码失败；查看 `doctor --json` 中 `smoke_test.details` 的 stderr |
| `vmaf_cpu_unavailable` | FFmpeg 缺少 `libvmaf` 滤镜；重新安装带 `--enable-libvmaf` 的 FFmpeg |
| `vmaf_option_unsupported` | 当前 libvmaf 不支持 `n_subsample`/`n_threads`；升级 FFmpeg，程序不会静默忽略抽样设置 |
| `ffmpeg_missing` / `ffprobe_missing` | 设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` 或检查 PATH |
| 任务中断（退出码 8） | `avenc resume --all`；已校验输出不会被重写，不完整临时文件会清理 |

完成实机验收后，可将结果补充到 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。
