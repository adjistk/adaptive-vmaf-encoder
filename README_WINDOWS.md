# Windows + NVIDIA 安装与使用

适用于 Windows 10/11 x64 + NVIDIA GPU（支持 NVENC）。本项目在 **RTX 4070 SUPER / 驱动 621.47 / Python 3.12** 上通过了 HEVC NVENC、AV1 NVENC、NVDEC、CPU libvmaf 与恢复/批处理集成测试；并在自建的 **FFmpeg n8.1.2 + libvmaf 3.2.0（含 `libvmaf_cuda`）** 构建上通过了 CUDA VMAF 实机验收（`avenc doctor` 退出码 0、`tests/hardware/test_cuda_vmaf.py` 2 passed、端到端 `--vmaf-backend cuda` 编码成功）。

## 1. 前置条件

1. **Python 3.11+**（验证环境 3.12.10）。
2. **NVIDIA 驱动**：建议较新版本（`nvidia-smi` 可用；验证环境 621.47）。
3. **FFmpeg 完整构建**：
   - 需要 `ffmpeg.exe` 与 `ffprobe.exe`；
   - 必须包含 `hevc_nvenc`、`av1_nvenc`、`libvmaf`；验证环境：`ffmpeg version 8.1.2-full_build-www.gyan.dev`（例：`winget install --id Gyan.FFmpeg`，或从 gyan.dev 下载 full build 并把 `bin` 目录加入 PATH）。
   - 要使用 CUDA VMAF，还需要 `libvmaf_cuda`、`scale_cuda`、`hwupload_cuda` 滤镜与 `cuda` hwaccel。gyan.dev / BtbN 的常见 Windows 预构建**不含** `libvmaf_cuda`：此时请显式使用 `--vmaf-backend cpu`，或换用自建构建（libvmaf 以 `-Denable_cuda=true` 构建，FFmpeg 以 `--enable-libvmaf --enable-cuda-llvm --enable-ffnvcodec --enable-nvenc --enable-nvdec --enable-cuvid` 构建；用 `ffmpeg -filters` 确认出现 `libvmaf_cuda`）。本次实机验收使用的自建构建位于 `C:\tools\ffmpeg-cuda\bin\`，构建参数与验证记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。
4. 将 FFmpeg 加入 PATH，或在当前终端设置：
   ```powershell
   $env:AVENC_FFMPEG = "C:\tools\ffmpeg-cuda\bin\ffmpeg.exe"
   $env:AVENC_FFPROBE = "C:\tools\ffmpeg-cuda\bin\ffprobe.exe"
   ```

## 2. 安装项目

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

诊断要点：
- `environment.platform_type` 应为 `windows_nvidia`；
- `encoders.hevc_nvenc.available` 与 `encoders.av1_nvenc.available` 应为 `true`（若显卡仅支持 HEVC，AV1 显示不可用并给出原因）；
- `cuda.cuda_hwaccel`、`cuda.nvdec_available` 应为 `true`；
- `evaluators.cpu.available` 应为 `true`；
- `evaluators.cuda.available` 取决于 FFmpeg 是否包含 `libvmaf_cuda`。本机使用自建 CUDA 构建时该项为 `true` 且 `avenc doctor` 退出码为 0；**若为 false，诊断状态为 `partial`、退出码 10，这是预期行为，不会静默回退**。

`doctor` 会执行真实的 2 秒短片段 smoke test（HEVC NVENC、AV1 NVENC、CPU libvmaf，以及支持时的 CUDA VMAF），不会用静态配置假报可用。

## 4. 编码

```powershell
# 默认目标 VMAF 95 / P5 90，使用 hevc_nvenc；Windows 默认 VMAF 后端为 cuda（auto）
# 含 libvmaf_cuda 的自建 FFmpeg 上可直接用 CUDA 后端：
avenc encode "D:\videos\input.mkv" --encoder hevc_nvenc --vmaf-backend cuda --json
# 若本机 CUDA VMAF 不可用，必须显式指定 CPU：
avenc encode "D:\videos\input.mkv" --encoder hevc_nvenc --vmaf-backend cpu --json

# 使用 AV1 NVENC
avenc encode "D:\videos\input.mkv" --encoder av1_nvenc --vmaf-backend cpu

# 指定输出与覆盖（默认绝不覆盖已有输出）
avenc encode "D:\videos\input.mkv" --output "D:\out\input.avenc.mkv" --overwrite

# 先预览（不编码、不创建输出、不写任务状态）
avenc encode "D:\videos\input.mkv" --dry-run --json

# 批量
avenc batch "D:\videos" --output "D:\videos_encoded" --recursive --json

# 查看/导出异常
avenc anomalies --export "D:\reports\anomalies.csv"

# 恢复被中断任务
avenc resume <task_id> --json
avenc resume --all --json
```

- **显式 CPU 回退**：`vmaf.allow_explicit_cpu_on_windows` 默认 `true`，允许通过 `--vmaf-backend cpu` 明确指定 CPU VMAF；程序不会在 CUDA 不可用时自动切换。若设为 `false`，则只能使用 CUDA。
- **10-bit 输入**：CUDA VMAF 仅直接支持其允许的像素格式；10-bit 4:2:0 会返回 `vmaf_cuda_pixel_format_unsupported`，请显式使用 `--vmaf-backend cpu`，程序不会自动降位深（除非配置显式授权）。
- **极小分辨率输入**：高度 <144 的素材（如 160x120）无法由 NVDEC 解码，CUDA 路径按设计明确失败（`vmaf_failed` / `search_unstable`），不会静默回退；请使用高度 ≥144 的常规输入或显式 `--vmaf-backend cpu`。
- **中文/空格/长路径**：使用参数列表直接调用 FFmpeg，不经过 shell；支持 Unicode 路径。

## 5. 运行测试

```powershell
python -m ruff check src tests
python -m mypy
python -m pytest tests/unit -q
python -m pytest tests/integration -q
python -m pytest tests/hardware/test_nvenc.py -v
python -m pytest tests/hardware/test_cuda_vmaf.py -v   # 需 FFmpeg 含 libvmaf_cuda；本机自建构建上 2 passed
```

## 6. 故障排查

| 现象 | 原因与处理 |
|---|---|
| `doctor` 退出码 10，`evaluators.cuda.available=false` | FFmpeg 构建不含 `libvmaf_cuda`；显式使用 `--vmaf-backend cpu`，或换用自建构建（libvmaf `-Denable_cuda=true` + FFmpeg `--enable-libvmaf --enable-cuda-llvm`，构建记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)） |
| `vmaf_failed`（stderr 含 `Video height ... not within range from 144 to 8192`） | 高度 <144 的极小素材无法 NVDEC 解码；使用常规分辨率输入或显式 `--vmaf-backend cpu` |
| `nvenc_smoke_test_failed` / `nvenc_option_unsupported` | 检查驱动、FFmpeg 构建的 NVENC SDK 版本；程序不会静默删除不支持的编码选项 |
| `vmaf_cuda_unavailable` / `vmaf_backend_not_allowed` | 使用 `--vmaf-backend cpu`（且配置允许）或安装支持 CUDA VMAF 的 FFmpeg |
| `ffmpeg_missing` / `ffprobe_missing` | 确认 PATH 或设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` |
| 编码被终止（退出码 8） | 运行 `avenc resume --all`；不完整临时文件会被清理，已有输出不会被半成品覆盖 |
| 任务被另一进程执行（`task_already_running`） | 等待另一进程结束；锁由操作系统在进程退出时自动释放 |

硬件验收记录与本机实测状态见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。
