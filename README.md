# Adaptive VMAF Encoder

面向 **Windows + NVIDIA** 与 **macOS Apple Silicon** 的本地 CLI 批量自适应视频编码工具。
它使用平台原生硬件编码器（HEVC NVENC / AV1 NVENC / HEVC VideoToolbox）配合 VMAF 引导的**有界质量参数搜索**、**搜索样本与独立验证样本不重叠**、**异常时扩大抽样**与**原子输出校验**，在可控计算成本下达到用户设定的感知质量目标（默认目标 VMAF 95、P5 ≥ 90）。

> 本项目第一版只正式支持上述两类平台；不会未经授权自动切换编码器、质量控制模式或 VMAF 后端。能力缺失时明确失败并给出结构化错误码。

## 平台支持与硬件验证

| 平台 | 编码器 | 质量参数 | 默认 VMAF 后端 | 本仓库实测状态 |
|---|---|---|---|---|
| Windows + NVIDIA | `hevc_nvenc` | `-cq`（10～45，初始 24） | `libvmaf_cuda`（`auto`） | 编码/NVDEC/CPU VMAF/CUDA VMAF 均已实机验证（CUDA VMAF 使用自建含 `libvmaf_cuda` 的 FFmpeg） |
| Windows + NVIDIA | `av1_nvenc` | `-cq`（10～55，初始 30） | `libvmaf_cuda`（`auto`） | 已实机验证（RTX 4070 SUPER） |
| macOS Apple Silicon ARM64 | `hevc_videotoolbox` | `-q:v` / QScale（30～90，初始 60） | CPU `libvmaf` | 代码与测试入口就绪，**实机 not_run** |

- **已验证环境**：Windows + NVIDIA GeForce RTX 4070 SUPER（驱动 621.47）；CPU/常规路径使用 FFmpeg `8.1.2-full_build-www.gyan.dev`（含 `libvmaf`，**不含** `libvmaf_cuda`），CUDA VMAF 使用自建 FFmpeg `n8.1.2`（libvmaf 3.2.0 以 `-Denable_cuda=true` 构建，含 `libvmaf_cuda`、`scale_cuda`、`hwupload_cuda`，位于 `C:\tools\ffmpeg-cuda\bin\`）。
- **CUDA VMAF**：已实机验证——`avenc doctor` 退出码 0（`evaluators.cuda.available=true`，smoke 30 帧 mean=95.21、`backend=cuda`）；`tests/hardware/test_cuda_vmaf.py` 2 passed（含 FFV1 参考样本软件解码 + `hwupload_cuda` 上传路径）；端到端 `avenc encode ... --vmaf-backend cuda` 成功且搜索候选均为 `backend=cuda`。gyan.dev / BtbN 等常见 Windows 预构建不含 `libvmaf_cuda`，此时 `doctor` 明确报告不可用（退出码 10），端到端集成测试使用**显式** `--vmaf-backend cpu`（非静默回退）。
- **macOS Apple Silicon**：当前环境无 Mac 实机，VideoToolbox / QScale / CPU VMAF 的真实硬件测试状态 `not_run`，测试入口见 `tests/hardware/test_videotoolbox.py`。
- 完整、如实的验收矩阵见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)。

## 安装

### Windows + NVIDIA

见 [README_WINDOWS.md](README_WINDOWS.md)。要点：Python 3.11+、NVIDIA 驱动、含 `libvmaf` 与 NVENC 的 FFmpeg 完整构建（CUDA VMAF 需自建含 `libvmaf_cuda` 的构建）、`pip install -e ".[dev]"`。

### macOS Apple Silicon

见 [README_MACOS.md](README_MACOS.md)。要点：macOS ARM64、`brew install ffmpeg`（含 `libvmaf` 与 `hevc_videotoolbox`）、`pip install -e ".[dev]"`。

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS: source .venv/bin/activate
python -m pip install -e ".[dev]"
avenc --help
```

可复现依赖：仓库提供 `uv.lock`，安装 [uv](https://docs.astral.sh/uv/) 后可执行 `uv sync --extra dev` 精确还原开发环境（`uv.lock` 同时包含 Windows 与 macOS 解析结果）。

如 FFmpeg 不在 PATH：设置环境变量 `AVENC_FFMPEG` 与 `AVENC_FFPROBE` 为可执行文件绝对路径。

## 快速开始

```bash
# 1) 环境诊断（JSON 稳定；退出码 0=正常，10=部分支持，3/4=严重缺失）
avenc doctor
avenc doctor --json

# 2) 只读探测媒体
avenc inspect input.mkv --json
avenc inspect input.mkv --expanded                 # 预览搜索/验证/扩大抽样计划（只读）
avenc inspect input.mkv --start 00:00:05 --duration 10   # 只读区间包统计

# 3) 单文件自适应编码
avenc encode input.mkv
avenc encode input.mkv \
  --output out/input.avenc.mkv \
  --encoder hevc_nvenc \
  --vmaf-backend cpu \
  --json

# 仅在 FFmpeg 提供 libvmaf_cuda 且显卡支持时（Windows 默认 auto 会选 CUDA，否则明确失败）：
avenc encode input.mkv --vmaf-backend cuda

# 4) 批量编码（并行数默认 1；同一 GPU 默认串行；单任务失败不影响其他任务）
avenc batch ./input --output ./output --recursive --json

# 5) 查看历史与恢复被中断任务
avenc history
avenc task show <task_id> --json
avenc resume <task_id>
avenc resume --all --json

# 6) 异常查看与导出
avenc anomalies
avenc anomalies <task_id> --json
avenc anomalies --export reports/anomalies.csv
```

默认输出命名：在输入同目录或 `--output-dir/--output` 指定目录生成 `<stem>.avenc.<ext>`。默认**绝不覆盖**已存在输出；需替换时显式 `--overwrite`（新文件先完整验证再原子替换）。

### 常用选项

| 命令 | 关键选项 |
|---|---|
| `encode` | `INPUT`；`--output` / `--output-dir`；`--encoder hevc_nvenc|av1_nvenc|hevc_videotoolbox`；`--vmaf-backend auto|cuda|cpu`；`--target-vmaf`；`--tolerance`；`--p5-minimum`；`--allow-best-effort`；`--overwrite`；`--dry-run`；`--config`；`--json` |
| `batch` | `INPUT_DIR`；`--output-dir/--output/-o`；`--recursive`；`--workers`；`--dry-run`；`--json`；与 `encode` 共用的编码/质量选项 |
| `inspect` | `INPUT`；`--expanded`；`--start`（秒或 `HH:MM:SS(.mmm)`）；`--duration`；`--json` |
| `resume` | `[TASK_ID]`；`--all`；`--json` |
| `anomalies` | `[TASK_ID]`；`--export PATH`；`--json` |
| `doctor` | `--json` |
| `history` / `task show` | `history` 支持 `--limit`；`task show TASK_ID --json` 查看单任务状态、阶段、候选与验证结果 |

> `--json` 模式下 stdout **仅输出机器可读 JSON**，诊断与进度信息不会混入；人类可读模式使用终端表格/彩色文本。

## 配置

- 默认配置见 [config.example.yaml](config.example.yaml)；可将其复制为 `config.yaml`（当前目录或用户配置目录），或通过 `avenc --config PATH` 指定配置文件。
- 配置由 Pydantic 严格校验（未知字段拒绝，越界值拒绝，例如 `verification.full_vmaf` 第一版仅允许 `false`、`sampling.expanded_segments` 仅允许 30～50、`sampling.deterministic` 仅允许 `true`）。
- 关键配置段：`quality`（目标/容差/P5/P1）、`sampling`（5s 片段、初始子采样 2、扩大子采样 1、验证 10 段、扩大 40 段、最小间隔 10s）、`search`（有界二分、最大尝试 8、缓存、单调性容差）、`vmaf`（模型/默认后端/显式 CPU 回退/禁止隐式位深转换；`log_format` 仅支持 `json`）、`nvidia`/`apple_silicon` 编码器选项与边界以及已接线的 `acceleration` 开关（`nvidia.acceleration.nvdec/libvmaf_cuda/scale_cuda/scale_npp`、`apple_silicon.acceleration.videotoolbox_decode/videotoolbox_scale/libvmaf_cpu`；无效取值会被配置校验拒绝）、`verification`（差异阈值/片段离散阈值/解码检查位置）、`streams`（不兼容流策略默认 `fail`、Dolby Vision 默认拒绝）、`storage`、`execution`（默认串行、每 GPU 1 槽、GPU 锁超时 `gpu_lock_timeout_seconds`、磁盘余量、超时）。

### 数据安全与“不静默切换”约束

- 输入文件只读，任何阶段都不修改输入；输出先写同目录临时文件 `*.partial.<task_id>.*`，校验通过后原子提交。
- 不静默切换编码器 / 质量控制模式 / VMAF 后端：VideoToolbox QScale 选项缺失返回 `videotoolbox_quality_mode_unavailable`；Windows 默认 CUDA 不可用且未显式 `--vmaf-backend cpu` 时返回 `vmaf_cuda_unavailable` / `vmaf_backend_not_allowed`；CUDA VMAF 不支持的像素格式（如 10-bit 4:2:0）返回 `vmaf_cuda_pixel_format_unsupported`，不自动降位深（除非配置显式授权像素格式适配，并在结果中记录）。
- 不支持的流（如 MKV/MP4 中无法复制的字幕/附件）默认使任务失败（`stream_copy_incompatible`）；仅当配置 `streams.unsupported_stream_policy: drop` 时显式丢弃并在报告中记录。
- 发现 Dolby Vision 输入默认拒绝（`dolby_vision_unsupported`），必须配置显式允许才继续。

## 编码工作流与统计口径

1. **探测与预检**：FFprobe 读取媒体信息（流、帧率、VFR、位深、色彩、章节、metadata、指纹）；只读输入，检查平台/编码器/像素格式/磁盘空间/输出冲突。
2. **固定抽样**：根据文件指纹与配置确定性生成搜索样本（5 秒片段：<10 分钟 5 段；10～60 分钟 8 段；1～2 小时 10 段；≥2 小时最多 16 段，带最小间隔）。参考样本以无损 FFV1（不可用时无损 x265）提取到 `temp/samples/`，记录时间点、时长、帧数、参考编码器、源指纹与样本清单指纹；先写临时文件并校验完整后原子提交，复用前校验时长/帧数。
3. **有界质量参数搜索**：在编码器允许的 `[min,max]` 内二分/收敛搜索（NVENC 数值越小质量越高；VideoToolbox QScale 数值越大质量越高）；每次候选编码 5s 样本并用 VMAF（初始 `n_subsample=2`）评估；检测非单调/约束反转并复核邻近点，异常时标记 `search_unstable`；边界内不可达标记 `quality_target_unreachable`（默认失败，`--allow-best-effort` 才显式接受最佳候选并标记降级）；成功候选在满足约束且体积最小的前提下选取。
4. **正式编码**：搜索前先用实际像素格式 + 目标容器/tag 做一次短片段兼容性预检；正式编码仅一次完整编码（输入视频为唯一重编码流，音频/字幕/附件按流策略 stream copy，章节与 metadata 保留），写临时输出并校验：可探测、编码 codec、分辨率、位深、帧率、时长、流数量/映射、章节、色彩元数据、基本解码检查（默认 0%、50%、95% 位置真实解码；以退出码为主，stderr 仅命中明确致命解码错误模式才判失败，其余记录为警告）。
5. **独立验证**：在**与搜索样本完全不重叠**的独立样本（默认最多 10 个 5s 片段，`n_subsample=2`）上评估已提交输出，比较目标 Mean/P5、与搜索阶段的均值差、片段间离散度以及逐片段异常。正常通过 → 状态 `completed`。
6. **扩大抽样**：验证触发异常时，扩大到配置的 30～50 个区间（默认 40，`n_subsample=1`），优先覆盖异常片段及其邻近区域，再均匀补足。采用保守口径：首次独立验证未通过即保留 `completed_with_warnings`（报告中标记 `quality_warning=true`），扩大抽样只用于确认/定位异常，即使扩大抽样未复现异常也不改判为通过；输出保留但明确警告。
7. **报告**：每个任务输出 JSON 报告、异常 JSON、汇总 CSV、异常 CSV 与 JSONL 事件日志。

> **重要统计口径**：VMAF 分数均来自固定/扩大抽样片段，是对全片质量的抽样估计，**不代表全片逐帧评估**；异常时间段仅代表抽样发现的位置，不能推断所有异常位置。第一版不支持全片 VMAF（`full_vmaf=true` 会被配置校验拒绝）。报告中始终写入该说明。

- **Mean VMAF**：参与评分帧的 VMAF 算术平均值。
- **P5 / P1**：对逐帧 VMAF 使用 nearest-rank 百分位（P5 = 最差 5% 边界，非插值）。
- **跨片段聚合**：总 Mean 与总 P5/P1 均基于所有参与评分帧合并后计算：总 Mean 为所有评分帧的算术平均，总 P5/P1 为合并逐帧分数的 nearest-rank 百分位（非先按片段计算再取最小值）。
- **片段异常**：片段 mean < `target_vmaf` 或 p5 < `p5_minimum`（若配置）；整体触发原因包括异常片段、验证均值低于目标、P5 低于下限、验证均值与搜索均值差超过 `search_verify_diff_threshold`、片段均值离散度超过 `segment_spread_threshold`。

报告字段（JSON/CSV 至少包含）：输入/输出路径、编码器与质量参数名/值、目标 VMAF/P5、搜索与验证/扩大的 Mean/P5/P1、异常时间段（秒）、异常原因、阶段（`verification` / `expanded_verification`）、抽样覆盖范围（段数、采样秒数、占全片百分比）、状态与警告、样本代理说明；异常 CSV 额外包含 `task_id`、`segment_index`、`n_subsample`、时间戳形式的 `start` 等，且明确注明异常位置不代表全片所有异常。

## 报告与数据目录

默认数据目录为本机用户数据目录（`--data-dir` 可覆盖）：

```
<data-dir>/
  config.yaml                 # 可选用户配置
  state/
    tasks/<task_id>.json      # 任务状态（Pydantic 校验、字段 schema 版本）
    cq_cache/<cache_key>.json # 候选评估缓存（上下文全覆盖，不完整候选不入缓存）
    events/<YYYY-MM-DD>.jsonl # 结构化事件日志（追加、单行 JSON）
    locks/                    # 任务锁 / 输入输出路径锁 / GPU 设备锁
  temp/encodes/<task_id>/     # 候选编码、VMAF 原始逐帧 JSON 日志
  temp/samples/<source_fingerprint>/  # 无损参考样本清单与片段
  reports/
    tasks/<task_id>.json      # 单任务报告
    anomalies/<task_id>.json  # 单任务异常报告
    summary.csv               # 所有任务汇总（每个任务一行）
    anomalies.csv             # 所有异常行（同一任务可多行）
    batches/<batch_id>.json   # 批量汇总
  logs/<task_id>/*.log        # 进程日志
```

示例输出见 [docs/examples/README.md](docs/examples/README.md)。

## 中断恢复与并发安全

- **状态持久化**：任务状态以“临时文件 + fsync + 原子替换”写入；字段变更校验合法状态转换；旧 schema 按需迁移，不支持时明确报错（`task_schema_unsupported`），绝不静默重置。
- **阶段恢复**：`avenc resume <task_id>` / `avenc resume --all` 只从最近一个已完成并落盘的阶段继续：
  - 探测/抽样中断：重新执行对应阶段，复用已生成的无损参考样本；
  - 搜索中断：复用已完成的候选评估缓存（仅完整成功候选进入缓存）；
  - 编码中断：清理不完整临时文件后重新编码，不将半成品当作结果；
  - 验证中断：已提交且校验通过输出不会被重写，只重新计算验证/扩大抽样。
- **提交崩溃窗口**：提交结果与 `encoded` 阶段同次原子落盘；若在 rename 成功但状态未落盘之间崩溃，恢复时校验最终输出大小/codec 后接管（`recovery_commit_adopted`）。
- **进程管理**：FFmpeg/FFprobe 不经 shell 执行，参数列表传参（支持空格、中文、Unicode、长路径）；支持超时与取消（先优雅终止再强制结束进程树）；日志文件轮转；中断时终止当前子进程并保存 `interrupted` 状态（退出码 8）。
- **锁与并发**：任务锁保证同一任务只有一个进程执行（第二个进程得到 `task_already_running`）；输入/输出路径锁从流水线开始持有，防止同一输入输出任务并行重复启动；Windows NVIDIA 编码任务默认通过 GPU 设备锁串行（`execution.gpu_tasks_per_device=1`），等待可被取消。
- **批处理隔离**：单个任务失败/中断不会丢失其他任务状态；扫描自动排除数据目录与输出目录（避免把输出再次当输入）；批量汇总原子写入；Ctrl+C 将未开始任务标记为 `interrupted` 以便恢复。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 成功（`completed` / `completed_with_warnings` / `doctor` 正常 / `dry-run` / 恢复成功） |
| 1 | 一般失败（FFmpeg 失败、输出校验失败、锁超时、状态/事件写入失败、搜索失败等） |
| 2 | 配置或用法错误（含 `output_exists`、`input_output_same`、`full_vmaf_not_supported`、参数非法） |
| 3 | 环境问题（FFmpeg/FFprobe 缺失、`doctor` 严重缺失、`environment_check_failed`） |
| 4 | 平台/硬件/能力不支持（编码器不可用、VMAF 后端不可用、像素格式不支持、选项不支持等） |
| 5 | 输入问题（文件不存在、不可探测、无主视频流、目标容器流复制不兼容、Dolby Vision 等） |
| 6 | 质量目标不可达（`quality_target_unreachable`） |
| 7 | 搜索不稳定（`search_unstable`） |
| 8 | 被中断（`interrupted`；可用 `avenc resume` 恢复） |
| 10 | `doctor` 部分支持（例如 Windows 无 CUDA VMAF 但 CPU VMAF 可用） |

批量命令退出码：全部成功为 0；存在失败时返回失败任务中非零退出码（优先首个失败任务）。`--json` 错误对象结构：`{"ok": false, "error": {"code","message","hint","exit_code","details"}}`。

### 错误码（与 `src/avenc/errors.py` 逐项对齐）

每个错误码固定映射退出码与中文处理建议；完整注册表见 [src/avenc/errors.py](src/avenc/errors.py)。常用分类：

- **配置/用法（2）**：`config_invalid`、`config_not_found`、`config_write_failed`、`invalid_argument`、`full_vmaf_not_supported`、`encoder_not_configured`、`unsupported_encoder_quality_combo`、`quality_parameter_out_of_bounds`、`input_output_same`、`output_exists`、`unsupported_container_tag`、`vmaf_backend_not_allowed`、`vmaf_backend_invalid`。
- **环境（3）**：`ffmpeg_missing`、`ffprobe_missing`、`platform_detection_failed`、`environment_check_failed`（`ffmpeg_failed`/`process_timeout`/`process_failed` 为 1）。
- **不支持/能力（4）**：`unsupported_platform`、`encoder_unavailable`、`encoder_unsupported`、`nvidia_gpu_unavailable`、`encoder_preflight_failed`、`nvenc_option_unsupported`、`nvenc_preset_unsupported`、`nvenc_smoke_test_failed`、`videotoolbox_unavailable`、`videotoolbox_quality_mode_unavailable`、`videotoolbox_smoke_test_failed`、`not_apple_silicon`、`pixel_format_unsupported`、`vmaf_cpu_unavailable`、`vmaf_cuda_unavailable`、`vmaf_cuda_pixel_format_unsupported`、`vmaf_pixel_format_mismatch`、`vmaf_duration_mismatch`、`vmaf_pixel_format_unsupported`、`vmaf_option_unsupported`、`vmaf_smoke_test_failed`、`vmaf_conversion_not_authorized`。
- **输入/输出（1/5）**：`input_missing`、`input_invalid`、`no_video_stream`、`ffprobe_failed`、`stream_copy_incompatible`、`container_incompatible`、`dolby_vision_unsupported`（5）；`output_missing`、`output_empty`、`output_not_probed`、`output_validation_failed`、`output_codec_mismatch`、`output_dimension_mismatch`、`output_duration_mismatch`、`output_stream_missing`、`decode_check_failed`、`color_metadata_changed`、`disk_space_insufficient`（1）。
- **VMAF/搜索（1/4/6/7）**：`vmaf_failed`、`vmaf_json_invalid`、`vmaf_no_frames`、`search_failed`、`no_candidates`（1）；`vmaf_timeline_mismatch`、`vmaf_frame_count_mismatch`（1）；`quality_target_unreachable`（6）；`search_unstable`（7）。
- **任务/存储/控制流（1/5/8）**：`task_not_found`（5）；`task_already_running`、`lock_timeout`、`task_schema_unsupported`、`task_state_invalid`、`internal_error`、`state_write_failed`、`event_log_failed`、`cache_invalid`、`cancelled`（1）；`interrupted`（8）。

## 故障排查建议

| 现象 | 处理 |
|---|---|
| `ffmpeg_missing` / `ffprobe_missing`（退出码 3） | 安装 FFmpeg，或设置 `AVENC_FFMPEG` / `AVENC_FFPROBE` 为绝对路径；`avenc doctor --json` 查看具体路径与版本 |
| `vmaf_cuda_unavailable`（Windows） | 当前 FFmpeg 未启用 `libvmaf_cuda` 或不满足 CUDA 条件；使用自建构建（libvmaf 以 `-Denable_cuda=true` 构建，FFmpeg 以 `--enable-libvmaf --enable-cuda-llvm --enable-ffnvcodec --enable-nvenc --enable-nvdec --enable-cuvid` 构建，`ffmpeg -filters` 含 `libvmaf_cuda`/`scale_cuda`/`hwupload_cuda`，构建记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)），或**显式**传 `--vmaf-backend cpu`（配置 `vmaf.allow_explicit_cpu_on_windows` 默认 true） |
| `videotoolbox_quality_mode_unavailable`（macOS） | 当前 `hevc_videotoolbox` 不支持 `-q:v`/QScale；升级 FFmpeg，程序不会静默改用其他码控模式 |
| `output_exists`（退出码 2） | 默认保护已有输出；确认后加 `--overwrite` 或更换输出路径 |
| `quality_target_unreachable`（退出码 6） | 目标 VMAF 在该编码器边界内不可达；降低 `--target-vmaf`/`--p5-minimum`，或显式 `--allow-best-effort` 接受最佳候选（报告会标记降级） |
| `search_unstable`（退出码 7） | 搜索响应非单调/约束反转；查看任务报告中的 `unstable_events` 与候选列表，检查素材或降低目标/更换编码器 |
| 任务中断 / 命令行被终止（退出码 8） | `avenc resume <task_id>` 或 `avenc resume --all`；`avenc task show <task_id> --json` 查看已完成阶段与事件 |
| `task_already_running` | 同一任务正由另一进程执行；等待结束或用 `avenc task show` / `avenc history` 观察；不要手工删除锁文件，OS 会在进程退出后自动释放 |
| 磁盘不足 / 临时空间 | 预留输入输出之外的临时空间（默认至少 2GB 余量检查）；可清理 `temp/encodes/` 中已完成任务目录 |
| 需要看具体 FFmpeg 错误 | 错误 JSON 的 `details.stderr` 与 `temp/encodes/<task_id>/logs/`、`state/events/<date>.jsonl` |

## 开发与测试

```bash
python -m ruff check src tests
python -m mypy
python -m pytest tests/unit -q                 # 纯单元测试（无需 FFmpeg/GPU）
python -m pytest tests/integration -q          # 真实 FFmpeg/FFprobe 集成（无对应硬件自动 skip）
python -m pytest tests/hardware -q             # 真实硬件验收入口（缺失能力明确 skip/not_run）
python -m pytest -q                            # 全部
```

- `tests/unit`：配置/模型/路径、进程服务、FFmpeg 解析、输出校验与流策略、抽样与统计、VMAF 校验、搜索、缓存、任务状态、存储与锁、CLI、报告、固定素材清单与哈希。
- `tests/integration`：真实进程超时/取消/非零退出、探测、真实编码（流与 metadata 保留、输入哈希不变、不覆盖/原子替换、dry-run）、CPU VMAF（`n_subsample=1/2`、逐帧 JSON、时间轴/像素格式拒绝）、独立验证正常与异常扩大抽样、5 个阶段的真实进程中断与恢复、任务锁跨进程并发拒绝、批量失败隔离与输出目录排除、固定素材属性与不兼容输入拒绝。
- `tests/hardware`：NVIDIA NVENC（HEVC/AV1 真实 smoke 与输出、GPU 设备锁）、CUDA VMAF、VideoToolbox；无对应硬件时带明确原因 skip。
- 固定测试素材与 SHA-256 见 [docs/test-assets.md](docs/test-assets.md)；硬件验收记录见 [docs/hardware-acceptance.md](docs/hardware-acceptance.md)；示例输出见 [docs/examples/README.md](docs/examples/README.md)。

## 已知限制

1. 第一版不支持全片 VMAF（`verification.full_vmaf` 仅允许 `false`）；所有 VMAF 均为抽样估计，报告会明确声明。
2. macOS Apple Silicon 的 VideoToolbox 与 CPU VMAF 路径未在本仓库验证环境中实机运行（状态 `not_run`），需在真实 Mac 上运行 `tests/hardware/test_videotoolbox.py` 验收。
3. 常见 Windows 预构建 FFmpeg（gyan.dev / BtbN）不含 `libvmaf_cuda`，CUDA VMAF 需自建构建（本验证机已用自建 FFmpeg n8.1.2 + libvmaf 3.2.0 实机验证）；高度 <144 的极小素材无法走 NVDEC 解码，CUDA 路径会明确失败，需改用常规分辨率或 `--vmaf-backend cpu`。
4. 仅支持 Windows + NVIDIA 与 macOS Apple Silicon ARM64；其他平台返回 `unsupported_platform`。
5. 输入版本改动（编辑/混流）会改变文件指纹并使缓存/样本计划失效，这是预期安全行为。
6. 多进程并行 `batch --workers > 1` 时，Windows NVIDIA 编码任务仍受 GPU 设备锁限制按 `gpu_tasks_per_device` 串行；跨任务同一输入/输出受路径锁保护。
