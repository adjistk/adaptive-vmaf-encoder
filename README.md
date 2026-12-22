# Adaptive VMAF Encoder

`avenc` 是一个本地运行的命令行视频编码工具：调用硬件编码器（NVIDIA NVENC / Apple VideoToolbox），通过少量抽样片段计算 VMAF，自动搜索合适的质量参数，让输出视频达到设定的感知质量目标。

它不追求固定码率，而是回答一个问题：**“在目标 VMAF 下，编码器用哪个质量参数最省体积？”**

- 只支持两个平台：**Windows + NVIDIA**、**macOS Apple Silicon（ARM64）**。
- 默认质量目标：**Mean VMAF ≥ 95，P5 VMAF ≥ 90**。
- 默认只做**抽样 VMAF**，不做全片逐帧 VMAF，计算成本可控。
- 安全优先：**不修改输入、不默认覆盖输出、不静默降级或切换后端、中断可恢复、输出先验证再原子替换**。

---

## 1. 支持的平台与验证状态

| 平台 | 可用编码器 | 质量参数 | 默认 VMAF 后端 | 当前验证状态 |
|---|---|---|---|---|
| Windows + NVIDIA | `hevc_nvenc` | `-cq`（10～45，初始 24，数值越小质量越高） | `cuda`（`libvmaf_cuda`） | 已实机验证（RTX 4070 SUPER） |
| Windows + NVIDIA | `av1_nvenc` | `-cq`（10～55，初始 30，数值越小质量越高） | `cuda` | 已实机验证 |
| macOS Apple Silicon | `hevc_videotoolbox` | `-q:v` / QScale（30～90，初始 60，数值越大质量越高） | `cpu`（`libvmaf`） | 已实机验证（Apple Silicon + Homebrew FFmpeg 9.0.2，2026-12-22）：`doctor` 退出码 0、`tests/hardware/test_videotoolbox.py` 2 passed |

几点需要提前知道：

- Windows 默认 VMAF 后端是 `cuda`。如果 FFmpeg 不含 `libvmaf_cuda`，程序会**明确失败**，不会自动切换。此时请显式加 `--vmaf-backend cpu`。
- 常见 Windows 预构建 FFmpeg（gyan.dev / BtbN）包含 `libvmaf` 但**不包含** `libvmaf_cuda`；使用 CUDA VMAF 需要自建 FFmpeg。
- 其他平台（Linux、Intel Mac、无 NVIDIA 的 Windows 等）会返回 `unsupported_platform`。
- 完整平台安装说明见 [README_WINDOWS.md](README_WINDOWS.md)、[README_MACOS.md](README_MACOS.md)；实机验收矩阵见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

---

## 2. 安装与第一次运行

### 前置条件

1. Python **3.11+**。
2. **FFmpeg / FFprobe**：
   - Windows：包含 `hevc_nvenc`、`av1_nvenc`、`libvmaf`；CUDA VMAF 还需 `libvmaf_cuda`、`scale_cuda`、`hwupload_cuda`。同时需要 NVIDIA 显卡和驱动（`nvidia-smi` 可用）。
   - macOS：`brew install ffmpeg`，需包含 `hevc_videotoolbox` 与 `libvmaf`。
3. FFmpeg 不在 `PATH` 时，设置环境变量：

```powershell
# Windows PowerShell
$env:AVENC_FFMPEG = "C:\tools\ffmpeg\bin\ffmpeg.exe"
$env:AVENC_FFPROBE = "C:\tools\ffmpeg\bin\ffprobe.exe"
```

```bash
# macOS
export AVENC_FFMPEG="$(which ffmpeg)"
export AVENC_FFPROBE="$(which ffprobe)"
```

### 安装

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS: source .venv/bin/activate
python -m pip install -e ".[dev]"
avenc --help
```

也可以使用 `uv sync --extra dev` 按 `uv.lock` 还原开发环境。

### 第一步：环境诊断

```bash
avenc doctor          # 人类可读表格
avenc doctor --json   # 机器可读 JSON
```

`doctor` 会真实执行短片段（约 2 秒）编码和 VMAF 测试，不会只读配置就假报“可用”。

退出码含义：`0` = 完全正常；`10` = 部分可用（例如没有 CUDA VMAF，但 CPU VMAF 可用）；`3` = FFmpeg 缺失；`4` = 平台/编码器/后端完全不可用。

### 第二步：编码

```bash
# 默认：Windows 用 hevc_nvenc + cuda；macOS 用 hevc_videotoolbox + cpu
avenc encode input.mkv

# Windows 没有 CUDA VMAF 时，显式使用 CPU 后端
avenc encode input.mkv --encoder hevc_nvenc --vmaf-backend cpu --json

# 指定输出文件（默认绝不覆盖已有输出）
avenc encode input.mkv --output out/input.avenc.mkv

# 允许覆盖（先验证新文件，再原子替换）
avenc encode input.mkv --output out/input.avenc.mkv --overwrite

# 只预览，不编码、不创建任务、不修改状态
avenc encode input.mkv --dry-run --json

# 批量处理目录
avenc batch ./input --output ./output --recursive --json

# 查看历史与任务详情
avenc history
avenc task show <task_id> --json

# 查看/导出异常
avenc anomalies
avenc anomalies --export reports/anomalies.csv

# 恢复被中断的任务
avenc resume <task_id>
avenc resume --all --json

# 生成可离线打开的任务分析可视化网页
avenc report web -o avenc-tasks.html
avenc report web --task <task_id> -o report.html --json
```

默认输出文件名为 `<原文件名>.avenc.<扩展名>`，放在输入文件同目录；也可用 `--output` / `--output-dir` 指定位置。

`avenc report web` 会读取 `state/tasks/*.json`（默认扫描全部历史任务），把结论、阶段时间线、搜索候选曲线、验证对比、逐段 VMAF、异常清单与编码命令内联为单个 HTML 文件，生成后默认用系统浏览器自动打开；加 `--no-open` 可关闭自动打开，`--json` 模式下也不会自动打开。网页可离线直接打开，无需联网或启动服务；设计说明见 [docs/task-analysis-web-blueprint.md](docs/task-analysis-web-blueprint.md)。

> 输出容器只支持 `.mkv`、`.mp4`、`.m4v`、`.mov`。输入是 `.avi`、`.ts` 等格式时，请显式指定输出文件，例如 `--output out.mkv`。

---

## 3. 命令速查

全局选项要写在子命令之前：`--config/-c PATH`、`--data-dir PATH`、`--verbose/-v`、`--version`。

| 命令 | 作用 | 常用选项 |
|---|---|---|
| `doctor` | 检查环境、编码器与 VMAF 后端（含真实短片段测试） | `--json` |
| `inspect INPUT` | 只读查看媒体信息、抽样计划或指定时间范围 | `--expanded`、`--start`、`--duration`、`--json` |
| `encode INPUT` | 单文件自适应编码 | `--output/-o`、`--output-dir`、`--encoder`、`--vmaf-backend auto\|cuda\|cpu`、`--target-vmaf`、`--tolerance`、`--p5-minimum`、`--overwrite`、`--allow-best-effort`、`--dry-run`、`--json` |
| `batch DIRECTORY` | 批量编码目录中的媒体文件 | `--output-dir/--output/-o`、`--workers`、`--recursive/--no-recursive`，以及 `encode` 的质量/编码选项、`--dry-run`、`--json` |
| `resume [TASK_ID]` | 恢复被中断/取消/异常退出的任务；省略 ID 或 `--all` 恢复全部 | `--all`、`--json` |
| `history` | 列出历史任务 | `--limit`（默认 20，最大 1000）、`--json` |
| `task show TASK_ID` | 查看单个任务的状态、候选、验证结果、状态历史 | `--json` |
| `anomalies [TASK_ID]` | 查看抽样发现的质量异常 | `--export PATH`、`--json` |
| `report web` | 根据任务 JSON 生成可离线打开的任务分析可视化网页（单文件 HTML），默认自动打开 | `--output/-o PATH`（默认 `avenc-tasks.html`）、`--task TASK_ID`（可重复）、`--no-open`、`--json` |
| `version` | 显示版本 | `--json` |

通用约定：

- `--json` 模式下，**stdout 只输出一个 JSON 结果**；进度、警告、诊断信息都走 stderr。
- 成功结果含 `ok: true`、`exit_code`、任务摘要等；失败结果结构为：
  `{"ok": false, "error": {"code", "message", "hint", "exit_code", "details"}}`。
- 所有错误码都有固定的退出码和中文处理建议，完整注册表在 [src/avenc/errors.py](src/avenc/errors.py)。

---

## 4. 使用中常见情况与处理

### 4.1 环境与 VMAF 后端

| 现象 | 原因 | 处理 |
|---|---|---|
| `ffmpeg_missing` / `ffprobe_missing`（退出码 3） | 找不到 FFmpeg/FFprobe | 安装并加入 `PATH`，或设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` 为绝对路径 |
| Windows 默认报 `vmaf_cuda_unavailable` 或 `vmaf_backend_not_allowed` | FFmpeg 不含 `libvmaf_cuda`，或配置禁用了 CUDA 后端 | 显式加 `--vmaf-backend cpu`（`vmaf.allow_explicit_cpu_on_windows` 默认 true），或换用含 `libvmaf_cuda` 的 FFmpeg |
| `doctor` 退出码 10 | 平台可用但默认能力不完整（常见于无 CUDA VMAF） | 这是预期状态，不表示程序坏了；按上一条显式使用 CPU 后端 |
| 10-bit 4:2:0 输入报 `vmaf_cuda_pixel_format_unsupported` | `libvmaf_cuda` 仅直接支持 YUV420P 8-bit / YUV444P16 | 显式使用 `--vmaf-backend cpu`；程序不会静默降位深 |
| 高度 < 144 的极小视频失败（`vmaf_failed` / `search_unstable`） | NVDEC 不支持过小分辨率 | 使用常规分辨率输入，或显式 `--vmaf-backend cpu` |
| macOS 报 `videotoolbox_quality_mode_unavailable` | 当前 FFmpeg 的 `hevc_videotoolbox` 不支持 `-q:v` / QScale | 升级 FFmpeg；程序不会静默改用码率控制 |
| macOS 报 `not_apple_silicon` / `unsupported_platform` | 不在 Apple Silicon ARM64 原生环境 | 确认 `platform.machine()` 为 `arm64`，并使用 ARM64 Python |
| 检测到多张 NVIDIA GPU 报 `environment_check_failed` | 第一版只支持单 GPU；GPU 锁可能与实际编码设备不一致 | 通过驱动/环境变量屏蔽多余 GPU 后重试 |
| GPU 相关报错 `nvenc_option_unsupported` / `nvenc_smoke_test_failed` | 驱动或 FFmpeg 构建不支持配置的编码选项，或短片段编码失败 | 查看 `doctor --json` 的 `smoke_test.details`；升级驱动/FFmpeg 或调整配置；程序不会静默删除不支持的选项 |
| 兼容性预检失败 `encoder_preflight_failed` | 实际像素格式 + 目标容器/tag + 编码参数的 1 秒测试编码失败 | 检查输入像素格式，或更换输出容器/编码器配置 |

### 4.2 输入文件相关

| 情况 | 程序行为 | 你需要知道的 |
|---|---|---|
| 输入文件不存在 / 不是媒体 / 无主视频流 | 返回 `input_missing`、`input_invalid`、`no_video_stream`（退出码 5） | 用 `avenc inspect` 先检查 |
| 输入是可变帧率（VFR） | 给出警告并继续 | 不会自动转 CFR，请留意时间轴与验证结果 |
| 输入是 HDR10 / HLG | 给出警告并继续 | 不做色调映射，输出色彩元数据会与输入比对 |
| 输入是 10-bit | 给出警告并继续 | 像素格式按显式映射表适配，不静默降位深；CUDA VMAF 可能不支持，需显式 CPU |
| 输入有多个视频流 | 主视频流重编码，其他视频流直接复制 | 探测阶段会给出提示 |
| 输入含封面（attached_pic）、附件、数据流、字幕 | 尽量复制；目标容器不支持时按下述流策略处理 | MP4/MOV 只支持复制 `mov_text` 字幕，不支持附件/数据流；MKV 基本都能保留 |
| 输入是 Dolby Vision | 默认拒绝：`dolby_vision_unsupported`（退出码 5） | 第一版不保证动态元数据保留；确认知情可在配置中设 `streams.allow_dolby_vision: true` |
| 输入被编辑/混流后再次恢复旧任务 | 文件指纹变化，返回 `task_state_invalid` | 这是安全设计；请重新 `encode` 建新任务 |

### 4.3 输出相关

| 现象 | 原因 | 处理 |
|---|---|---|
| `output_exists`（退出码 2） | 目标输出已存在，默认不覆盖 | 换输出路径，或显式 `--overwrite` |
| `input_output_same`（退出码 2） | 输出路径与输入相同 | 指定不同的输出路径 |
| `container_incompatible`（退出码 5） | 输出扩展名不在 mkv/mp4/m4v/mov 中 | 显式指定受支持的输出文件扩展名 |
| `stream_copy_incompatible`（退出码 5） | 某个流无法复制到目标容器（如 MKV 字幕/附件复制到 MP4） | 改用 `.mkv`，或在配置中设 `streams.unsupported_stream_policy: drop` 显式丢弃（会记录在报告里） |
| `disk_space_insufficient`（退出码 1） | 输出目录可用空间低于 `execution.minimum_free_space_gb`（默认 2GB） | 清理磁盘或调低阈值 |
| `output_validation_failed` / `output_codec_mismatch` / `output_duration_mismatch` / `decode_check_failed` 等 | 正式输出未通过完整性或解码校验 | 查看任务 JSON 报告的 `output_validation` 与 stderr 日志；临时文件会被隔离保留（默认 `storage.keep_failed_temp: true`） |

### 4.4 质量与搜索

| 现象 | 原因 | 处理 |
|---|---|---|
| `quality_target_unreachable`（退出码 6） | 在编码器质量参数边界内找不到满足 Mean/P5 的候选 | 降低 `--target-vmaf` / `--p5-minimum`，或显式 `--allow-best-effort` 接受最佳候选（会标记降级、状态为 `completed_with_warnings`） |
| `search_unstable`（退出码 7） | 质量响应非单调、约束反转，且邻近验证仍无法确认 | 查看任务报告里的候选与 `unstable_events`，检查素材或更换目标/编码器 |
| 状态为 `completed_with_warnings` | 独立验证发现异常、验证被跳过、或使用了降级模式 | **输出会保留**，但报告会标 `quality_warning=true`，异常清单会给出抽样位置 |
| 视频很短（例如 5 秒） | 无法生成与搜索样本不重叠的独立验证样本 | 自动跳过独立验证并标记 `completed_with_warnings`，这是设计内的警告路径 |
| 验证异常后触发“扩大抽样” | 首次独立验证失败时扩大到 30～50 段（默认 40，`n_subsample=1`）确认/定位异常 | 保守口径：首次验证失败即保留 `completed_with_warnings`，扩大抽样不会把失败改判为通过 |
| 报告里的 VMAF 分数和全片感觉不一致 | 所有分数都来自抽样片段，不是全片逐帧评估 | 报告始终带有“抽样估计”说明；第一版不支持全片 VMAF |

### 4.5 批量处理

- `batch` 递归扫描目录（`--no-recursive` 可关闭），支持常见视频扩展名；自动排除隐藏目录、数据目录、输出目录，以及文件名含 `.avenc.`、`.partial.`、`.backup.`、`.failed.` 的文件，避免把输出当成输入。
- 单个任务失败/中断不会影响其他任务；每个任务都有独立状态和报告，批处理最后生成汇总文件和 `batches/batch_*.json`。
- 默认 `workers=1`；`--workers` 可提高并发，但 Windows NVIDIA 任务仍受 GPU 设备锁限制，默认同一块 GPU 一次只跑 1 个编码任务（`execution.gpu_tasks_per_device=1`）。
- 批量退出码：全部成功为 0；有失败任务时取首个失败任务的非零退出码；否则按 `quality_target_unreachable`(6) → `search_unstable`(7) → `interrupted`(8) → `cancelled`(1) 返回。
- 目录中没有可处理媒体文件会返回 `input_invalid`。

### 4.6 中断、恢复与并发

- 按 `Ctrl+C` 或被终止时，当前任务标记为 `interrupted`（退出码 8）；批处理中尚未开始的任务也会标记为 `interrupted`。
- 恢复命令：`avenc resume <task_id>` 或 `avenc resume --all`。
- 只有 `interrupted`、`cancelled` 或仍处于进行中状态（例如崩溃遗留）的任务可以恢复；已经 `completed` / `failed` / `quality_target_unreachable` / `search_unstable` 的终态任务不能恢复，需要重新 `encode`。
- 恢复只从最近一个已完成并落盘的阶段继续：
  - 探测/抽样中断：复用已生成的无损参考样本（复用前会校验时长与帧数）；
  - 搜索中断：复用已完成候选的评估缓存；
  - 编码中断：清理不完整临时文件后重新编码；
  - 编码已提交：不会重写已提交输出，只重新做验证/扩大抽样；
  - 提交崩溃窗口：若原子替换已完成但状态未落盘，恢复时会校验输出大小和 codec 后接管。
- 并发保护：
  - 同一任务被另一进程执行 → `task_already_running`；
  - 同一输入/输出路径被另一任务占用 → `lock_timeout`；
  - GPU 锁等待超时默认 3600 秒，等待过程可被 `Ctrl+C` 中断；
  - 锁由操作系统文件锁实现，进程退出/崩溃会自动释放，**不要手工删除锁文件**。

### 4.7 配置与状态

- 配置查找顺序：命令行 `--config` > 环境变量 `AVENC_CONFIG` > 当前目录 `config.yaml` > 用户配置目录 `config.yaml` > 内置默认值。
- 配置由 Pydantic 严格校验：**未知字段直接拒绝，越界值直接拒绝**，例如：
  - `verification.full_vmaf` 只能为 `false`；
  - `sampling.expanded_segments` 只能是 30～50；
  - `sampling.deterministic` 只能为 `true`；
  - `platform.auto_detect` 只能为 `true`；
  - `vmaf.log_format` 只能是 `json`；
  - `apple_silicon.acceleration.libvmaf_cpu` 只能为 `true`，`videotoolbox_scale` 不能为 `true`。
- 任务创建时会把当时的配置快照写入任务记录；恢复任务时使用任务自己的快照，不会受后来改配置影响。
- 搜索缓存命中后会按当前任务的质量阈值**重新判定是否通过**，不会沿用旧阈值的结果。
- 失败任务默认保留隔离后的临时输出（`storage.keep_failed_temp: true`），方便排查；可手动清理 `temp/encodes/<task_id>/`。

---

## 5. 工作原理与代码流程

### 5.1 核心思路

传统固定码率编码不关心画面内容，而固定质量参数（CQ/CRF）又难以跨素材稳定达到目标画质。本工具的做法是：

1. **确定性抽样**：从视频中均匀取少量片段（默认每段 5 秒）。
2. **有界搜索**：在编码器允许的质量参数范围内，用二分/收敛方式尝试若干候选；每个候选只需编码这些片段并算 VMAF。
3. **选最优候选**：在满足质量约束的候选里，选样本体积最小的参数。
4. **完整编码一次**：用选中的参数正式编码整片。
5. **独立验证**：在**与搜索片段完全不重叠**的片段上再次评估输出；异常时扩大抽样确认/定位。
6. **安全提交**：全程写临时文件，输出校验通过后才原子替换为正式文件。

所有 VMAF 分数都是抽样估计，**不代表全片逐帧评估**；报告会明确写入这一说明。

### 5.2 代码结构

| 目录/文件 | 职责 |
|---|---|
| [src/avenc/cli/](src/avenc/cli/) | Typer 命令入口、人类可读/JSON 输出 |
| [src/avenc/core/orchestrator.py](src/avenc/core/orchestrator.py) | 单任务全流程编排、阶段推进、失败处理、恢复、dry-run |
| [src/avenc/core/sampler.py](src/avenc/core/sampler.py) | 确定性抽样计划、参考片段提取与缓存清单 |
| [src/avenc/core/cq_search.py](src/avenc/core/cq_search.py) | 有界二分质量参数搜索、非单调检测 |
| [src/avenc/core/quality_evaluator.py](src/avenc/core/quality_evaluator.py) | 候选片段编码 + VMAF 评估、独立验证片段评估 |
| [src/avenc/core/verifier.py](src/avenc/core/verifier.py) | 验证/扩大抽样阶段与保守通过口径 |
| [src/avenc/core/anomaly_detector.py](src/avenc/core/anomaly_detector.py) | 质量约束判定、分段异常检测 |
| [src/avenc/core/cache.py](src/avenc/core/cache.py) | 候选评估缓存键与读写校验 |
| [src/avenc/core/batch_manager.py](src/avenc/core/batch_manager.py) | 批量扫描、并发 worker、失败隔离与汇总 |
| [src/avenc/core/reports.py](src/avenc/core/reports.py) | 单任务报告、汇总 CSV、异常 CSV/JSON |
| [src/avenc/encoders/](src/avenc/encoders/) | 编码器适配器（NVENC HEVC/AV1、VideoToolbox HEVC） |
| [src/avenc/evaluators/](src/avenc/evaluators/) | CPU/CUDA libvmaf 评估器与统计口径 |
| [src/avenc/services/](src/avenc/services/) | 进程执行、FFmpeg/FFprobe、流策略、输出校验与原子提交、文件锁、存储 |
| [src/avenc/acceleration/](src/avenc/acceleration/) | 平台/GPU/编码器/VMAF 后端能力探测（doctor） |
| [src/avenc/models/](src/avenc/models/) | 配置、媒体信息、任务状态、抽样与结果模型 |
| [src/avenc/errors.py](src/avenc/errors.py) | 错误码、退出码与处理建议注册表 |
| [src/avenc/paths.py](src/avenc/paths.py) | 数据目录结构 |

### 5.3 单任务完整流程

```text
avenc encode INPUT
  │
  ├─ 解析配置与命令行覆盖项，解析输出路径（检查输出冲突/容器扩展名）
  ├─ 能力检测（与 doctor 同源，含真实 smoke test）
  ├─ 创建任务记录（queued），获取任务锁 / 输入输出路径锁 / GPU 槽位锁
  │
  ├─ 1. 探测（probing）
  │      FFprobe 读取流信息、分辨率、帧率、位深、色彩、章节、元数据
  │      计算输入文件 SHA-256 指纹
  │      检查 Dolby Vision / VFR / HDR / 10-bit / 多流等提示
  │
  ├─ 2. 抽样（sampling）
  │      根据文件指纹 + 配置生成确定性的搜索样本计划
  │      提取无损参考片段（优先 FFV1，失败时退化 libx265 lossless）
  │      写入 temp/samples/<source_fingerprint>/ 并原子提交清单
  │
  ├─ 3. 质量参数搜索（searching）
  │      解析编码器与 VMAF 后端（不静默切换）
  │      做 1 秒目标格式兼容性预检（像素格式 + 容器/tag + 编码参数）
  │      有界二分搜索：候选编码搜索片段 → VMAF → 判断约束
  │      命中缓存则直接复用；发现非单调/约束反转则做有限邻近验证
  │
  ├─ 4. 正式编码（encoding）
  │      对整片做一次完整编码（仅主视频重编码，其余流按策略复制）
  │      写入同目录临时文件 <stem>.partial.<task_id>.<ext>
  │      输出校验：codec、分辨率、位深、帧率、时长、流数量、章节、色彩元数据
  │      基本解码检查：默认在 0%、50%、95% 位置各解码 1 秒
  │      校验通过后原子替换为正式输出（--overwrite 时先备份旧文件）
  │
  ├─ 5. 独立验证（verifying）
  │      生成与搜索样本完全不重叠的验证片段（默认最多 10 段，n_subsample=2）
  │      从正式输出提取片段并与原始参考片段逐段算 VMAF
  │      判定整体 Mean/P5、片段异常、片段离散度、与搜索均值的差异
  │
  ├─ 6. 扩大抽样（expanded_verification，仅验证失败时）
  │      扩大到 30～50 段（默认 40，n_subsample=1）
  │      优先覆盖异常片段及其左右邻近位置，其余均匀补足
  │      只用于确认/定位异常，不会把首次验证失败改判为通过
  │
  └─ 7. 报告与终态（completed / completed_with_warnings / ...）
         写单任务 JSON 报告、异常 JSON、汇总 CSV、异常 CSV 与事件日志
```

### 5.4 抽样规则

| 阶段 | 片段时长 | 数量 | `n_subsample` | 说明 |
|---|---|---|---|---|
| 搜索 | 默认 5 秒 | 时长 <10 分钟：5 段；10～60 分钟：8 段；1～2 小时：10 段；≥2 小时：最多 16 段 | 2 | 按最小间隔 10 秒均匀分布；视频短于等于 5 秒时整片作为 1 段 |
| 独立验证 | 5 秒 | 默认最多 10 段 | 2 | 从候选位置中剔除与搜索片段重叠的区间，再均匀挑选 |
| 扩大抽样 | 5 秒 | 默认 40 段（配置允许 30～50） | 1 | 先放异常片段及相邻片段，再均匀补足；不重叠 |

- 所有计划都是**纯函数、确定性**，不使用随机数；相同文件指纹和配置得到相同的片段计划。
- 抽样计划有 `plan_fingerprint`，参考样本以文件指纹 + 计划指纹缓存，复用前校验可探测性、时长和帧数。
- 输入文件被修改会改变指纹，使旧样本和缓存自然失效，这是预期的安全行为。

### 5.5 质量参数搜索算法

实现见 [src/avenc/core/cq_search.py](src/avenc/core/cq_search.py)。

- **统一质量坐标**：适配器提供 `quality_order()`，数值越大代表质量越高。NVENC 的 CQ 越大质量越低，VideoToolbox 的 QScale 越大质量越高，搜索器不依赖原生数值方向。
- **有界候选**：任何候选都必须落在编码器配置的 `[min, max]` 内；每次评估（包括非单调复核）都计入 `max_attempts`（默认 8）。
- **约束**：候选通过需同时满足 `Mean VMAF ≥ target_vmaf` 且 `P5 VMAF ≥ p5_minimum`（若配置了 P5 下限）。
- **搜索过程**：
  1. 先评估初始参数（NVENC HEVC 24 / AV1 30 / VideoToolbox 60）。
  2. 若尚无通过候选：向更高质量方向二分推进，最高质量边界仍不满足则判定不可达。
  3. 若已有通过候选：若 Mean 已落在 `[target, target + tolerance]` 且 P5 达标则提前停止；否则尝试更低质量参数寻找更小体积，直到区间收敛或达到次数上限。
  4. 最终在通过约束的候选中选**样本字节数最小**的；体积相同则优先 Mean 更高、质量坐标更高的候选。
- **非单调与约束反转**：如果更低质量候选的 Mean 反而比更高质量候选高出超过 `monotonicity_tolerance`（默认 1.0），或更高质量候选未通过而更低质量候选通过，会用两者中间参数做有限复核；仍无法确认则返回 `search_unstable`，不会把未充分验证的参数称为最佳。
- **不可达处理**：默认返回 `quality_target_unreachable`（退出码 6）；只有显式 `--allow-best-effort` 才选择质量最好的已测候选继续，并标记降级（`satisfiable=false`，警告，最终 `completed_with_warnings`）。
- **候选缓存**：缓存键覆盖输入 SHA-256、编码器、质量值、FFmpeg 版本与配置摘要、GPU 模型/驱动、平台、编码参数摘要、VMAF 模型/文件哈希、VMAF 后端与滤镜摘要、抽样计划指纹、抽样预处理、像素格式、色彩配置、程序版本与缓存 schema。只有完整成功的候选才写入缓存；任何上下文变化都会使缓存失效。

### 5.6 VMAF 统计口径

实现见 [src/avenc/evaluators/stats.py](src/avenc/evaluators/stats.py)。

- **逐帧分数**：由 libvmaf 输出 JSON 日志解析；`n_subsample=2` 表示每 2 帧取 1 帧参与评分。
- **Mean VMAF**：所有参与评分帧的算术平均值。
- **P5 / P1**：对逐帧分数使用 **nearest-rank** 百分位（排序后取 `ceil(p × N) - 1` 对应值），不是插值。
- **跨片段聚合**：先把所有片段的参与评分帧合并，再统一计算 Mean / P5 / P1；不是“先每个片段算分再取最小值”。
- **P1**：只记录在报告中，当前版本不作为通过/失败门槛。
- **验证触发原因**（任一出现即视为验证未通过）：
  - 验证整体 Mean < `target_vmaf`；
  - 验证整体 P5 < `p5_minimum`；
  - 片段均值极差（max - min）> `segment_spread_threshold`（默认 5.0）；
  - `|搜索均值 - 验证均值|` > `search_verify_diff_threshold`（默认 2.0）；
  - 任意片段自身 Mean < `target_vmaf` 或 P5 < `p5_minimum`（记为异常片段）。

### 5.7 输出校验与原子提交

实现见 [src/avenc/services/output_manager.py](src/avenc/services/output_manager.py)。

- 正式编码先写到与最终文件同目录的临时文件 `<stem>.partial.<task_id>.<ext>`，确保原子替换在同一文件系统内完成。
- 校验内容：
  - 临时文件存在且非空、可被 FFprobe 读取；
  - 输出视频 codec 与请求的编码器一致；
  - 有效分辨率（考虑旋转元数据）与显示宽度一致；
  - 位深、帧率（容差 1%）、时长（容差约 `max(0.5s, 2 帧) + 0.2% 时长`）一致；
  - 视频/音频/字幕/附件/数据流数量符合流策略预期，章节数量一致；
  - 色彩元数据（range / space / transfer / primaries）与输入一致；
  - 在配置的位置执行基本解码检查（默认 0%、50%、95%）；以退出码为主，stderr 命中明确致命错误模式才判失败，其他 stderr 只记录为警告。
- 校验失败时任务失败，临时文件会被隔离到任务工作目录或删除，**绝不会被当成正式输出**。
- 校验通过后执行原子提交：
  - 不覆盖：直接 `os.replace(temp, final)`；
  - 覆盖（`--overwrite`）：先把旧输出重命名为 `<stem>.backup.<task_id>.<ext>`，替换成功后删除备份；替换失败则恢复旧输出。

### 5.8 流策略与数据安全

- **输入只读**：任何阶段都不写入输入文件；探测阶段计算 SHA-256 作为指纹。
- **主视频**：唯一被重编码的流；其他视频流、音频、字幕、附件、数据流按流策略复制（stream copy）。
- **容器能力**：
  - MKV：支持复制字幕、附件、数据流、封面；
  - MP4 / M4V / MOV：只支持复制 `mov_text` 字幕，不支持附件/数据流/封面。
- 无法复制的流默认使任务失败（`stream_copy_incompatible`）；配置 `streams.unsupported_stream_policy: drop` 时显式丢弃并在报告中记录。
- 章节与 metadata 默认复制（`streams.copy_chapters` / `copy_metadata`）。
- 不静默切换或不降级的原则：
  - 不自动切换编码器或 VMAF 后端；
  - 不把 QScale 静默换成码率控制；
  - 不静默降位深或转换像素格式（除非显式配置 `vmaf.allow_implicit_pixel_depth_conversion: true`，并在结果中记录）；
  - 不静默丢弃不兼容流；
  - 不静默接受 Dolby Vision。

### 5.9 任务状态、持久化与恢复

状态定义见 [src/avenc/models/task.py](src/avenc/models/task.py)。

```text
queued → probing → sampling → searching → encoding → verifying → expanded_verification
                                                                  ↓
                                                     completed / completed_with_warnings
任意进行中阶段可转入 failed / interrupted / cancelled
searching 可转入 quality_target_unreachable / search_unstable
interrupted / cancelled / 进行中状态可被 resume 恢复到进行中阶段
completed / failed / quality_target_unreachable / search_unstable 为不可恢复终态
```

- 状态文件以“同目录临时文件 + flush + fsync + 原子替换”写入，并校验合法状态转换。
- 每次阶段完成都会写入 `completed_phases`；恢复时跳过已完成阶段。
- 状态 schema 有版本号与迁移注册表；无法迁移或版本不支持时明确报 `task_schema_unsupported`，不会静默重置。
- 提交前会记录 `pending_commit` 信息（临时文件、最终路径、备份路径、大小）；恢复时据此处理崩溃窗口。
- 子进程调用统一经过 `ProcessRunner`：参数数组直接调用、不经过 shell（支持空格/中文/Unicode 路径）、支持超时与取消、先优雅终止再强制结束进程树、stderr 日志大小轮转、失败原因分类。

### 5.10 报告和目录

默认数据目录由 platformdirs 决定（系统用户数据目录），可用 `--data-dir` 或 `AVENC_DATA_DIR` 覆盖：

```text
<data-dir>/
  state/
    tasks/<task_id>.json        # 任务完整记录（状态、阶段、候选、验证、错误等）
    cq_cache/<cache_key>.json   # 候选评估缓存（完整上下文）
    events/<YYYY-MM-DD>.jsonl   # 结构化事件日志（每行一个 JSON）
    locks/                      # 任务锁 / 输入输出路径锁 / GPU 锁
  temp/
    samples/<source_fingerprint>/   # 无损参考片段与样本清单
    encodes/<task_id>/              # 候选片段、VMAF 日志、验证片段、隔离临时文件
  reports/
    tasks/<task_id>.json        # 单任务 JSON 报告
    anomalies/<task_id>.json    # 单任务异常报告
    summary.csv                 # 所有任务汇总（每个任务一行，按 task_id 更新）
    anomalies.csv               # 所有异常行（同一任务可多行）
    batches/batch_<时间>.json   # 批量汇总
  logs/<task_id>/*.log          # FFmpeg/FFprobe 等进程日志
```

单任务报告包含：输入/输出路径、编码器与质量参数、目标 VMAF/P5、搜索/验证/扩大的 Mean/P5/P1、异常时间段与原因、验证阶段、抽样覆盖范围（段数、采样秒数、占全片百分比）、状态与警告、抽样估计说明。实时事件日志包括任务创建、阶段开始/完成、候选评估、选参、输出校验、验证结果、状态转换等，可用于排查问题。

---

## 6. 配置说明

完整默认值与注释见 [config.example.yaml](config.example.yaml)。复制为 `config.yaml` 或通过 `avenc --config PATH` 指定即可生效。

| 配置段 | 关键项与默认值 | 说明 |
|---|---|---|
| `quality` | `target_vmaf: 95.0`、`tolerance: 0.3`、`p5_minimum: 90.0`、`p1_minimum: null` | 目标 Mean、搜索提前停止容差、P5 下限；P1 仅记录 |
| `sampling` | 每段 5s、初始子采样 2、扩大子采样 1、验证 10 段、扩大 40 段、最小间隔 10s、确定性 `true` | 抽样计划参数；`expanded_segments` 仅允许 30～50 |
| `search` | 有界二分、最大尝试 8、缓存开启、`allow_best_effort: false`、单调性容差 1.0 | 搜索预算与不稳定判定 |
| `vmaf` | 模型 `version=vmaf_v0.6.1`、Windows 默认 `cuda`、macOS 默认 `cpu`、允许 Windows 显式 CPU、禁止隐式位深转换、`log_format: json` | VMAF 模型与后端策略 |
| `nvidia` | HEVC/AV1 的 CQ 边界与初始值、`preset p7`、`tune hq`、`rc vbr`、`multipass fullres`、AQ、`rc_lookahead 32`；`acceleration` 控制 NVDEC / CUDA VMAF / scale_cuda / scale_npp | NVENC 编码参数与加速开关；不支持的选项不会被静默删除 |
| `apple_silicon` | QScale 30～90（初始 60）、MP4/MOV `tag_mp4: hvc1`、解码 `auto`、`libvmaf_cpu: true` | VideoToolbox 参数 |
| `verification` | `full_vmaf: false`、验证输出解码、检查位置 `[0.0, 0.5, 0.95]`、搜索-验证差阈值 2.0、片段离散阈值 5.0 | 独立验证与异常触发条件；第一版不支持全片 VMAF |
| `streams` | 不兼容流策略 `fail`、Dolby Vision 默认拒绝、复制章节/metadata | 流保留与安全策略 |
| `storage` | JSON/JSONL 报告格式、`keep_failed_temp: true` | 报告与失败临时文件保留 |
| `execution` | 默认 `workers 1`、每 GPU 1 槽、GPU 锁超时 3600s、进程超时 `null`、最小剩余空间 2GB、默认不覆盖 | 并发、超时与磁盘保护 |

注意：配置采用严格校验，未知字段或越界值会导致 `config_invalid`（退出码 2）；改动配置后，旧任务的配置快照不会变，新任务才会使用新配置。

---

## 7. 退出码与错误处理

| 退出码 | 含义 |
|---|---|
| 0 | 成功（`completed` / `completed_with_warnings` / `dry-run` / 恢复成功 / doctor 正常） |
| 1 | 一般失败（FFmpeg 失败、输出校验失败、锁超时、状态写入失败、搜索失败等） |
| 2 | 配置或用法错误（`config_invalid`、`output_exists`、`input_output_same`、`full_vmaf_not_supported`、参数非法等） |
| 3 | 环境问题（FFmpeg/FFprobe 缺失、`environment_check_failed`、doctor 严重缺失） |
| 4 | 平台/硬件/能力不支持（编码器不可用、VMAF 后端不可用、像素格式不支持、选项不支持等） |
| 5 | 输入问题（文件不存在/不可探测、无视频流、流复制不兼容、Dolby Vision、`task_not_found` 等） |
| 6 | 质量目标不可达（`quality_target_unreachable`） |
| 7 | 搜索不稳定（`search_unstable`） |
| 8 | 被中断（`interrupted`，可用 `avenc resume` 恢复） |
| 10 | `doctor` 部分支持（例如无 CUDA VMAF，但 CPU VMAF 可用） |

常见错误码与处理：

| 错误码 | 退出码 | 处理建议 |
|---|---|---|
| `config_invalid` / `config_not_found` | 2 | 按提示检查 `config.yaml` 字段或 `--config` 路径 |
| `output_exists` | 2 | 换输出路径或显式 `--overwrite` |
| `ffmpeg_missing` / `ffprobe_missing` | 3 | 设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` 或检查 `PATH` |
| `vmaf_cuda_unavailable` / `vmaf_backend_not_allowed` | 4 / 2 | 显式 `--vmaf-backend cpu` 或换含 `libvmaf_cuda` 的 FFmpeg |
| `encoder_unavailable` / `encoder_unsupported` / `vmaf_cpu_unavailable` | 4 | 运行 `avenc doctor` 查看具体能力与原因 |
| `vmaf_cuda_pixel_format_unsupported` | 4 | 10-bit 等格式改用 `--vmaf-backend cpu` |
| `videotoolbox_quality_mode_unavailable` | 4 | 升级 macOS FFmpeg；不会静默改用其他码控 |
| `stream_copy_incompatible` | 5 | 改用 MKV，或配置 `streams.unsupported_stream_policy: drop` |
| `dolby_vision_unsupported` | 5 | 确认知情后配置 `streams.allow_dolby_vision: true` |
| `quality_target_unreachable` | 6 | 降低目标/P5，或 `--allow-best-effort` 显式降级 |
| `search_unstable` | 7 | 查看任务报告候选与 `unstable_events`，调整目标或素材 |
| `interrupted` | 8 | `avenc resume <task_id>` / `avenc resume --all` |
| `task_already_running` | 1 | 等待另一进程结束；不要手工删锁文件 |
| `internal_error` | 1 | 查看数据目录 `logs/internal_error_<task_id>.log` 中的堆栈 |

完整错误码注册表见 [src/avenc/errors.py](src/avenc/errors.py)。

---

## 8. 开发与测试

```bash
python -m ruff check src tests
python -m mypy
python -m pytest tests/unit -q          # 纯单元测试，不需要 FFmpeg/GPU
python -m pytest tests/integration -q   # 真实 FFmpeg/FFprobe 集成测试（缺硬件自动 skip）
python -m pytest tests/hardware -q      # 真实硬件验收（缺能力明确 skip/not_run）
python -m pytest -q                     # 全部
```

- `tests/unit`：配置/模型/路径、进程服务、FFmpeg 解析、输出校验与流策略、抽样与统计、VMAF 校验、搜索、缓存、任务状态、锁、CLI、报告等。
- `tests/integration`：真实编码、流与 metadata 保留、不覆盖与原子替换、dry-run、CPU VMAF、独立验证与扩大抽样、阶段中断恢复、任务锁并发拒绝、批量失败隔离等。
- `tests/hardware`：NVENC、CUDA VMAF、VideoToolbox 真实硬件入口；无对应硬件时跳过并说明原因。
- 固定测试素材见 [docs/test-assets.md](docs/test-assets.md)，示例输出见 [docs/examples/README.md](docs/examples/README.md)，实机验收记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

---

## 9. 已知限制

1. 第一版不支持全片 VMAF（`verification.full_vmaf` 只能为 `false`）；所有 VMAF 都是抽样估计，异常位置也只代表抽样发现的位置。
2. 常见 Windows 预构建 FFmpeg 不含 `libvmaf_cuda`；CUDA VMAF 需要自建 FFmpeg。高度小于 144 的素材无法由 NVDEC 解码，CUDA 路径会明确失败，需改用常规分辨率或 `--vmaf-backend cpu`。
3. 仅支持 Windows + NVIDIA 与 macOS Apple Silicon ARM64；仅支持单张 NVIDIA GPU；仅支持 `.mkv`、`.mp4`、`.m4v`、`.mov` 输出容器。
4. 输入文件被编辑或混流会改变指纹，使缓存和参考样本失效，需要重新执行任务。
5. 多进程 `batch --workers > 1` 时，Windows NVIDIA 编码任务仍受 GPU 设备锁限制按 `gpu_tasks_per_device` 串行；同一输入/输出路径受路径锁保护。
6. 删除 `temp/encodes/` 中已完成任务目录不会影响历史任务与报告，但正在运行或可恢复任务的临时文件请不要手动删除。
