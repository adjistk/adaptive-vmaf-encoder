# Windows + NVIDIA 使用说明

本文只补充 **Windows 10/11 x64 + NVIDIA GPU** 的平台专属内容：环境准备、FFmpeg 选择、`doctor` 预期结果、Windows 注意事项与硬件验收。

通用安装步骤、全部命令、质量流程与故障排查见主文档 [README.md](README.md)。

> 当前仓库的实测环境为 RTX 4070 SUPER + 自建含 `libvmaf_cuda` 的 FFmpeg；详细验收记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

## 1. 前置条件

1. **Python 3.11+**。
2. **NVIDIA 驱动**：`nvidia-smi` 可用，建议使用较新驱动。
3. **FFmpeg 完整构建**（`ffmpeg.exe` 与 `ffprobe.exe`）：
   - 必须包含 `hevc_nvenc`、`av1_nvenc`、`libvmaf`。
   - 可用 `winget install --id Gyan.FFmpeg` 安装完整构建，或从 gyan.dev 下载 full build 并将 `bin` 目录加入 `PATH`。
4. **CUDA VMAF（可选）**：
   - 需要 FFmpeg 额外包含 `libvmaf_cuda`、`scale_cuda`、`hwupload_cuda` 滤镜与 CUDA hwaccel。
   - gyan.dev / BtbN 等常见 Windows 预构建**不含** `libvmaf_cuda`。此时无需折腾构建，显式使用 `--vmaf-backend cpu` 即可。
   - 如确需 CUDA 后端，需要自建 FFmpeg：libvmaf 以 `-Denable_cuda=true` 构建，FFmpeg 以 `--enable-libvmaf --enable-cuda-llvm --enable-ffnvcodec --enable-nvenc --enable-nvdec --enable-cuvid` 构建，并确认 `ffmpeg -filters` 含 `libvmaf_cuda`。具体构建参数见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。
5. 如果 FFmpeg 不在 `PATH`，在 PowerShell 中指定：

```powershell
$env:AVENC_FFMPEG = "C:\tools\ffmpeg-cuda\bin\ffmpeg.exe"
$env:AVENC_FFPROBE = "C:\tools\ffmpeg-cuda\bin\ffprobe.exe"
```

> 第一版仅支持**单张 NVIDIA GPU**；检测到多张 GPU 时编码会明确失败。

## 2. 安装

```powershell
cd adaptive-vmaf-encoder
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
avenc --help
```

## 3. 环境诊断

```powershell
avenc doctor
avenc doctor --json | Out-File -Encoding utf8 doctor.json
```

预期结果：

- `environment.platform_type` 为 `windows_nvidia`；
- `encoders.hevc_nvenc.available`、`encoders.av1_nvenc.available` 为 `true`（显卡不支持 AV1 时，AV1 会显示不可用并给出原因）；
- `cuda.cuda_hwaccel`、`cuda.nvdec_available` 为 `true`；
- `evaluators.cpu.available` 为 `true`；
- `evaluators.cuda.available` 取决于 FFmpeg 是否含 `libvmaf_cuda`：
  - 含 `libvmaf_cuda`：`true`，`status=ok`，退出码 `0`；
  - 不含 `libvmaf_cuda`：`false`，`status=partial`，退出码 `10`。这是预期行为，程序不会静默回退到 CPU。

`doctor` 会执行真实的短片段编码与 VMAF smoke test，不会仅凭静态配置报告可用。

## 4. 常用命令

```powershell
# 有 CUDA VMAF 的 FFmpeg：默认后端为 cuda
avenc encode "D:\videos\input.mkv" --encoder hevc_nvenc --vmaf-backend cuda --json

# 普通预构建 FFmpeg：显式使用 CPU 后端
avenc encode "D:\videos\input.mkv" --encoder hevc_nvenc --vmaf-backend cpu --json

# 使用 AV1 NVENC
avenc encode "D:\videos\input.mkv" --encoder av1_nvenc --vmaf-backend cpu

# 指定输出并允许覆盖（默认绝不覆盖已有输出）
avenc encode "D:\videos\input.mkv" --output "D:\out\input.avenc.mkv" --overwrite

# 预览，不编码、不创建任务
avenc encode "D:\videos\input.mkv" --dry-run --json

# 批量处理
avenc batch "D:\videos" --output "D:\videos_encoded" --recursive --json

# 异常导出、中断恢复与任务分析网页
avenc anomalies --export "D:\reports\anomalies.csv"
avenc resume <task_id> --json
avenc resume --all --json
avenc report web -o avenc-tasks.html
```

## 5. Windows 平台注意事项

- **默认后端与显式 CPU**：`vmaf.allow_explicit_cpu_on_windows` 默认为 `true`，允许通过 `--vmaf-backend cpu` 明确指定 CPU VMAF；CUDA 不可用时程序不会自动切换。若配置改为 `false`，则只能使用 CUDA。
- **10-bit 输入**：`libvmaf_cuda` 仅直接支持 YUV420P 8-bit / YUV444P16。10-bit 4:2:0 会返回 `vmaf_cuda_pixel_format_unsupported`，请改用 `--vmaf-backend cpu`；程序不会自动降位深。
- **极小分辨率**：高度小于 144 的素材无法由 NVDEC 解码，CUDA 路径会明确失败（`vmaf_failed` / `search_unstable`）；请使用常规分辨率输入或 `--vmaf-backend cpu`。
- **单 GPU 限制**：检测到多张 NVIDIA GPU 时会返回 `environment_check_failed`，请先屏蔽多余 GPU。
- **GPU 并发**：同一块 GPU 默认一次只运行一个 NVENC 编码任务（`execution.gpu_tasks_per_device=1`）。`batch --workers > 1` 时，NVENC 任务仍会被 GPU 设备锁串行化。
- **中文/空格/长路径**：FFmpeg 以参数数组直接调用，不经过 shell，支持 Unicode 路径。
- **输出容器**：仅支持 `.mkv`、`.mp4`、`.m4v`、`.mov`；MP4/MOV 不能复制非 `mov_text` 字幕或附件流，默认失败，可改用 MKV 或配置 `streams.unsupported_stream_policy: drop`。

## 6. 测试与硬件验收

```powershell
python -m ruff check src tests
python -m mypy
python -m pytest tests/unit -q
python -m pytest tests/integration -q
python -m pytest tests/hardware/test_nvenc.py -v
# 仅当 FFmpeg 含 libvmaf_cuda 时执行
python -m pytest tests/hardware/test_cuda_vmaf.py -v
```

- `test_nvenc.py`：验证 HEVC/AV1 NVENC 真实编码与 GPU 设备锁。
- `test_cuda_vmaf.py`：验证 CUDA VMAF 与 FFV1 参考样本上传路径；当前实测 2 passed。
- 缺少对应能力时测试会明确失败或跳过，不会伪造通过。
- 验收结果与构建记录统一维护在 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

## 7. Windows 常见故障

| 现象 | 处理 |
|---|---|
| `doctor` 退出码 10、`evaluators.cuda.available=false` | FFmpeg 不含 `libvmaf_cuda`；显式加 `--vmaf-backend cpu`，或改用自建 CUDA FFmpeg |
| `vmaf_cuda_unavailable` / `vmaf_backend_not_allowed` | 显式 `--vmaf-backend cpu`（需配置允许），或安装支持 CUDA VMAF 的 FFmpeg |
| `vmaf_cuda_pixel_format_unsupported` | 输入像素格式不被 CUDA VMAF 直接支持；改用 `--vmaf-backend cpu` |
| `vmaf_failed`（stderr 含 `Video height ... not within range from 144 to 8192`） | 素材高度小于 144；使用常规分辨率输入或 `--vmaf-backend cpu` |
| `environment_check_failed`（多 GPU） | 屏蔽多余 NVIDIA GPU 后重试 |
| `nvenc_smoke_test_failed` / `nvenc_option_unsupported` | 检查驱动与 FFmpeg 构建版本；程序不会静默删除不支持的编码选项 |
| `ffmpeg_missing` / `ffprobe_missing` | 检查 `PATH`，或设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` |
| 任务被另一进程执行（`task_already_running`） | 等待另一进程结束；锁由操作系统在进程退出后自动释放 |

其他通用现象（输出已存在、目标不可达、搜索不稳定、中断恢复、批量处理等）见 [README.md](README.md) 第 4 节。
