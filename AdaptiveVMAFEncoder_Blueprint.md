# Adaptive VMAF Encoder — 开发蓝图

> **文档用途：** 本文档是交给 AI 生成可运行项目代码的工程实施规范。AI 应以本文件为实现契约，而不是只生成目录、空类或示例命令。
>
> **产品定位：** Windows NVIDIA 与 macOS Apple Silicon 双平台、本地 CLI、批量视频重编码、基于 VMAF 的自适应质量参数搜索。
>
> **可靠性目标：** 本项目第一版追求本地任务级高可靠性、可恢复性、故障隔离和数据安全；不属于分布式集群或多节点高可用服务。

---

## 0. AI 执行总约束

AI 必须按阶段实现，并遵守以下约束：

1. 先检查当前仓库，再给出简短实施计划；不得在未检查现有代码前覆盖用户文件。
2. 先实现可运行的最小纵向流程，再逐步增加能力。每个阶段都必须有可执行测试。
3. 不得用空文件、`pass`、`TODO`、`NotImplementedError` 或伪造成功结果代替功能实现。确实未实现的功能必须明确报错并列入限制说明。
4. 所有 FFmpeg / FFprobe 调用必须经过统一的进程服务；禁止 `shell=True`，禁止拼接 shell 命令字符串。
5. 不得静默切换编码器、VMAF 后端、像素格式、位深、色彩空间或码率控制模式。发生回退时必须由配置明确授权，并在 CLI、事件日志和报告中记录。
6. 不得覆盖原始输入文件。默认不得覆盖已存在的最终输出文件。
7. 只有在输出文件完成探测、基本解码验证和质量验证后，才能把任务标记为成功。
8. 搜索参数、VMAF 分数、文件大小和缓存数据必须保留来源、版本、配置与时间戳，便于复现。
9. 对不支持的输入、硬件或 FFmpeg 构建，应提供具体错误码、检测结果和可操作的处理建议，不允许假报成功。
10. 第一版不引入 SQLite、Web UI、云服务、远程任务队列、机器学习预测模型或非必要 GPU 滤镜。

## 1. 产品目标与范围

### 1.1 核心目标

对输入视频执行以下处理：

1. 探测视频流、音频流、字幕流、容器、分辨率、帧率、时长、像素格式、位深、色彩信息和流元数据。
2. 根据运行平台与实际能力选择受支持的硬件编码器。
3. 创建固定、可复现的初始抽样片段。
4. 使用编码器专属质量参数进行有边界搜索。
5. 通过 VMAF 估计候选参数的感知质量。
6. 选择在质量约束内、抽样编码体积最小的已测试候选参数。
7. 对完整视频执行一次正式编码。
8. 使用与搜索样本不同的独立片段验证正式输出。
9. 验证异常时扩大抽样并输出异常片段清单；不得因异常自动执行全片 VMAF。
10. 保存任务、事件、缓存与报告，支持批量处理、恢复和历史查询。

### 1.2 明确不做的事情

- 不承诺相同 VMAF 分数等于绝对相同的主观观感。
- 不承诺 VMAF 95 对每个输入视频都可达到。
- 不把抽样搜索结果描述成数学意义上的全局最优参数。
- 不在第一版执行全片 VMAF。
- 不保证 Dolby Vision 动态元数据完整保留。
- 不自动做 HDR 到 SDR 转换、色调映射、降分辨率或帧率转换。
- 不支持 Linux 作为正式目标平台。
- 不提供分布式、多节点或服务器 SLA。

### 1.3 输入与输出原则

- 输入：FFprobe 能识别、包含至少一个可处理视频流的媒体文件。
- 默认处理第一个非 attached-picture 的主视频流；其他流按流保留策略处理。
- 默认输出到用户指定目录；若未指定，则输出到输入文件同目录下的独立文件名，例如 `movie.avenc.mkv`。
- 默认沿用输入容器扩展名。若目标容器与编码格式或其他流不兼容，任务必须给出清楚错误，不得静默丢弃流。
- 不允许输入路径与输出路径相同。
- 默认不覆盖已有输出；只有用户显式使用 `--overwrite` 才允许替换，并且必须先完成临时输出验证。

## 2. 平台与编码器支持矩阵

| 运行环境 | 正式视频编码器 | 质量参数 | VMAF 默认后端 | 解码优先级 |
|---|---|---|---|---|
| Windows + NVIDIA | `hevc_nvenc` | NVENC `-cq` | `libvmaf_cuda`，兼容性不满足时按策略报错 | NVDEC / CUDA，必要时软件解码用于探测或明确授权的回退 |
| Windows + NVIDIA | `av1_nvenc` | NVENC `-cq` | `libvmaf_cuda`，兼容性不满足时按策略报错 | NVDEC / CUDA，必要时软件解码用于探测或明确授权的回退 |
| macOS Apple Silicon ARM64 | `hevc_videotoolbox` | `-q:v` / QScale 映射 | CPU `libvmaf` | VideoToolbox，失败时允许软件解码 |

### 2.1 平台约束

- Windows 必须检测真实 NVIDIA GPU、驱动、NVENC、NVDEC、CUDA 滤镜和 `libvmaf_cuda`，不得仅凭操作系统名称判定支持。
- AV1 NVENC 是否可用依赖 GPU 架构、驱动、FFmpeg 构建和 SDK 版本。HEVC 可用不代表 AV1 一定可用。
- macOS 必须确认 ARM64，且执行一次短片段 VideoToolbox HEVC 质量模式测试。
- macOS 不引入 CUDA，不以 Metal 质量评估作为第一版依赖。
- 不支持的硬件编码器必须在 `doctor` 中显示为 unsupported / unavailable，并说明原因。

## 3. 技术选型与依赖

### 3.1 运行时技术

| 功能 | 选型 | 要求 |
|---|---|---|
| 语言 | Python 3.11+ | 类型标注，跨平台路径处理 |
| 多媒体探测 | FFprobe CLI | JSON 输出，解析错误必须可诊断 |
| 编码和解码 | FFmpeg CLI | 通过统一 ProcessRunner 执行 |
| NVIDIA 编码 | NVENC | HEVC、AV1 分别实现适配器 |
| NVIDIA 解码 | NVDEC | 优先硬件解码，不强制 CUVID 专用解码器 |
| NVIDIA 质量评估 | `libvmaf_cuda` | 仅在能力和输入格式兼容时使用 |
| macOS 编码 | VideoToolbox | HEVC 硬件编码 |
| macOS 质量评估 | `libvmaf` | CPU 实现 |
| CLI | Typer | 命令和参数统一定义 |
| 配置校验 | Pydantic v2 + PyYAML | 启动时校验配置并提供字段级错误 |
| 终端输出 | Rich | 进度和表格，不影响 JSON 输出模式 |
| 路径与状态目录 | platformdirs | 用户数据目录跨平台一致 |
| 文件锁 | portalocker | 跨平台任务锁和 GPU 设备锁 |
| 测试 | pytest + pytest-cov | 单元测试、集成测试、硬件验收测试分层 |
| 代码质量 | Ruff + mypy | CI 中执行 |

### 3.2 依赖管理

- 使用 `pyproject.toml` 作为唯一 Python 项目配置入口。
- FFmpeg / FFprobe 作为外部程序依赖，不在 Python 包中假定存在某个固定发行版。
- `doctor` 必须显示 FFmpeg 版本、构建配置、可执行文件路径和关键功能检测结果。
- README 分别说明 Windows NVIDIA 与 macOS Apple Silicon 的 FFmpeg 安装和构建要求。
- 依赖版本应在项目配置中声明兼容范围，并通过 lock 文件或可复现安装说明固定开发环境。

## 4. 总体架构

采用分层模块化架构，不把 FFmpeg 参数、质量搜索、任务状态和报告逻辑混写在 CLI 中。

### 4.1 模块职责

- `cli`：解析命令、参数和输出格式；不直接拼接 FFmpeg 命令。
- `core`：任务编排、抽样计划、质量搜索、验证和异常判断。
- `encoders`：每种编码器独立的参数映射与能力适配器。
- `evaluators`：CPU VMAF 与 CUDA VMAF 独立实现。
- `acceleration`：硬件能力检测、设备选择、硬件帧与滤镜能力。
- `services`：FFmpeg / FFprobe 进程、文件存储、锁、日志和文件系统操作。
- `models`：任务、媒体信息、编码配置、搜索结果、质量结果和报告的数据模型。
- `reports`：CSV / JSON 报告导出。

### 4.2 关键接口

编码器接口至少提供：

```python
class EncoderAdapter(Protocol):
    name: str

    def detect_capabilities(self, env: RuntimeEnvironment) -> EncoderCapabilities: ...
    def validate_quality_parameter(self, value: int | float) -> None: ...
    def build_video_args(self, config: EncodeConfig, quality_value: int | float) -> list[str]: ...
    def quality_order(self, value: int | float) -> float: ...
    def get_search_bounds(self) -> SearchBounds: ...
    def smoke_test(self, runner: ProcessRunner, workspace: Path) -> SmokeTestResult: ...
```

VMAF 评估接口至少提供：

```python
class VmafEvaluator(Protocol):
    name: str

    def detect_capabilities(self, env: RuntimeEnvironment) -> EvaluatorCapabilities: ...
    def validate_input_pair(self, distorted: MediaInfo, reference: MediaInfo) -> None: ...
    def evaluate(self, request: VmafRequest) -> VmafResult: ...
```

### 4.3 统一质量方向

搜索算法不能直接比较不同编码器的原生质量数值。

- NVENC：原生 `cq` 数值越大通常代表压缩越强、质量越低；适配器必须把原生值转换成统一的质量排序坐标。
- VideoToolbox：原生 QScale / quality 数值越大通常代表目标质量越高；同样由适配器转换。
- 搜索器只能读取 `quality_order()` 的排序结果，不允许自行假设所有编码器的数值方向一致。
- 每个编码器独立保存搜索边界、尝试历史和缓存；HEVC、AV1、VideoToolbox 之间不得混用历史参数。

## 5. 编码参数规范

以下值是初始默认值，不是适用于所有 GPU、FFmpeg 版本和输入文件的永久保证。每个参数必须先通过 `ffmpeg -h encoder=...` 能力检测，并通过短片段 smoke test。

### 5.1 Windows HEVC NVENC

初始参数：

```text
-c:v hevc_nvenc
-preset p7
-tune hq
-rc vbr
-cq 24
-b:v 0
-multipass fullres
-spatial-aq 1
-temporal-aq 1
-aq-strength 8
```

搜索参数：最低 CQ 10，最高 CQ 45，初始 CQ 24，最大尝试次数 8。

### 5.2 Windows AV1 NVENC

初始参数：

```text
-c:v av1_nvenc
-preset p7
-tune hq
-rc vbr
-cq 30
-b:v 0
-multipass fullres
-spatial-aq 1
-temporal-aq 1
-aq-strength 8
```

搜索参数：最低 CQ 10，最高 CQ 55，初始 CQ 30，最大尝试次数 8。

说明：NVENC 参数范围和可用项取决于 FFmpeg 构建时使用的 SDK 头文件版本、GPU 和驱动。实际运行以 `ffmpeg -h encoder=hevc_nvenc` / `av1_nvenc` 和 smoke test 为准。`rc-lookahead`、AQ 和 multipass 均为可检测的可选参数；某个选项不支持时，不得无提示删除后继续编码。

### 5.3 macOS HEVC VideoToolbox

编码器：`hevc_videotoolbox`

初始参数：

```text
-c:v hevc_videotoolbox
-q:v 60
```

- 对 MOV / MP4 容器，按容器要求设置 `-tag:v hvc1`；不得对所有容器无条件添加该 tag。
- 初始搜索范围 30～90，默认 60，最大尝试次数 8。
- 当前 FFmpeg VideoToolbox 实现会将 QScale 归一化后写入 Apple 的 `kVTCompressionPropertyKey_Quality`；按当前实现，`-q:v 60` 对应约 `0.60` 的 VideoToolbox 质量属性（上限截断为 1.0）。这不是跨版本的永久接口保证，仍须以本机 FFmpeg 构建和 smoke test 为准。
- `-q:v` 的实际支持情况必须通过当前 FFmpeg 构建的 `ffmpeg -h encoder=hevc_videotoolbox` 和短片段编码测试确认。
- 若当前构建不支持 QScale / 质量模式，必须返回 `videotoolbox_quality_mode_unavailable`，不能静默改为 CRF、平均码率或其他编码模式。
- 不得把 VideoToolbox 的数值 60 与 NVENC CQ 24 直接比较。

### 5.4 音视频流策略

- 默认重新编码主视频流。
- 音频、字幕、章节、常规元数据和其他可兼容流默认 stream copy。
- 不支持复制到目标容器的流必须使任务失败并给出流索引、类型和 FFmpeg 错误；用户可以显式配置丢弃策略。
- 默认不重新编码音频，避免不必要的质量损失和额外时间。
- 多视频流、附件、字体、数据流和封面流必须在探测结果中明确列出；不能默默遗漏。
- HDR10 / HLG 的静态色彩信息、色彩 primaries、transfer、matrix、range 和相关 metadata 应在源与输出探测结果中比对并记录。
- Dolby Vision 动态元数据第一版不承诺完整保留；发现 Dolby Vision 输入时必须给出 warning，并按配置选择拒绝处理或允许在用户知情下继续。

## 6. VMAF 评估系统

### 6.1 通用原则

- FFmpeg `libvmaf` 的第一个输入是 distorted（压缩后视频），第二个输入是 reference（原始视频）。
- 两个输入必须正确对齐时间轴，不能只因为画面尺寸相同就假定帧同步。
- 评估前检查帧数、时间戳、帧率模式、分辨率、像素格式、位深、色彩空间和 range。
- 不允许为了通过 VMAF 滤镜而自动做空间缩放、降低位深或色彩转换，除非对应转换由用户配置明确授权且记录在报告中。
- 时间区间抽样和 `n_subsample` 是两个不同的优化维度，必须分别实现。

### 6.2 VMAF 参数

```yaml
vmaf:
  model: "version=vmaf_v0.6.1"
  initial_n_subsample: 2
  expanded_n_subsample: 1
  threads: 0
  log_format: json
```

`n_subsample=2` 表示按间隔抽帧计算 VMAF；它主要减少 VMAF 特征计算工作量，不代表解码器可以等比例跳过所有帧。

### 6.3 Windows CUDA VMAF

- 默认后端为 `libvmaf_cuda`。
- 只有在 GPU、CUDA FFmpeg 滤镜、CUDA frames、VMAF 构建和输入像素格式都满足条件时才启动。
- 优先使用 NVDEC 将参考视频和失真视频解码为 CUDA frames，再使用可用的 `scale_cuda` 做必要且不改变分辨率/色彩语义的格式适配，最终输入 `libvmaf_cuda`。
- 可以使用 `scale_npp`，但它是可选优化，不能成为第一版的必需依赖。
- 不要求所有处理步骤都强行运行在 GPU 上；编码和 VMAF 评估属于不同任务阶段。
- 当前 FFmpeg 上游 CUDA VMAF 实现列出的底层受支持格式包括 `YUV420P` 与 `YUV444P16`；这并不等同于“任意 8-bit / 10-bit 输入均支持”，并且不同 FFmpeg 版本可能变化。必须运行时检查具体格式和滤镜连接能力。特别是 10-bit 4:2:0 不得假定可直接进入 CUDA VMAF。
- 不得为了使用 CUDA VMAF 而静默把 10-bit 转为 8-bit。格式不兼容时，默认返回 `vmaf_cuda_pixel_format_unsupported`；用户可以显式指定 `--vmaf-backend cpu`，前提是 CPU `libvmaf` 可用。
- `--vmaf-backend cuda` 表示强制 CUDA；能力不满足时必须失败。
- `--vmaf-backend cpu` 表示用户显式指定 CPU。
- `--vmaf-backend auto` 依照平台默认策略选择，但所有选择和回退必须在输出中显式显示并写入日志，绝不允许静默回退。

### 6.4 macOS CPU VMAF

- 默认使用标准 `libvmaf` CPU 滤镜。
- 视频编码和可用时的解码优先使用 VideoToolbox。
- VMAF 质量计算使用 CPU，不引入未经验证的 Metal 替代实现。
- VideoToolbox 解码失败时可使用软件解码，但必须记录实际解码器。

### 6.5 时间轴与像素格式校验

- 参考和失真视频应取自同一源时间区间。
- 评估前对比 PTS 起点、时间基、帧率和可用帧数。
- 对齐时使用明确的 PTS 归一化方案；不得在没有日志的情况下丢帧或复制帧。
- 两个输入分辨率不同则默认判定为评估前置条件失败，不得为了得到分数而擅自缩放。
- 8-bit SDR、10-bit SDR、HDR10、HLG 分别使用可验证的评估配置；不同色彩模型或 VMAF 后端的结果不得混合缓存。

### 6.6 VMAF 统计口径

VMAF JSON 必须保留原始逐帧分数。报告统一计算：

- `mean_vmaf`：所有参与评分帧分数的算术平均值。
- `p5_vmaf`：逐帧分数的第 5 百分位数。
- `p1_vmaf`：逐帧分数的第 1 百分位数。
- `segment_mean_vmaf`：每个抽样区间的平均分。
- `segment_p5_vmaf`：每个抽样区间的 P5。
- `frame_count`：实际参与评分的帧数。

百分位数使用固定的 nearest-rank 规则：排序后取 `ceil(p * N) - 1` 对应的零基索引（索引下限为 0）。必须在 README 中写明该口径，避免跨运行环境统计差异。

## 7. 自适应抽样系统

### 7.1 搜索阶段初始样本

按原始视频时长决定初始区间数量：

| 视频时长 | 区间数量 | 每段时长 |
|---|---:|---:|
| 10 分钟以内 | 5 | 5 秒 |
| 10～60 分钟 | 8 | 5 秒 |
| 1～2 小时 | 10 | 5 秒 |
| 2 小时以上 | 16 | 5 秒 |

要求：

- 均匀覆盖视频时长，并避免只取开头片段。
- 可通过场景检测优先增加场景变化附近的候选位置，但场景检测不是第一版硬依赖。
- 抽样方案必须确定性生成；同一文件指纹和相同配置必须得到相同的样本清单。
- 所有搜索候选必须复用同一份样本清单。
- 样本片段缓存到 `temp/samples/`，并记录时间点、持续时间、帧数、源文件指纹和样本清单指纹。
- 视频不足以容纳默认数量的 5 秒区间时，按可用时长减少区间数，不得产生越界时间段。

### 7.2 搜索阶段编码

- 对每个候选质量参数，仅编码固定抽样区间。
- 每个候选记录分段输出体积、总样本体积、总样本时长、平均样本码率和 VMAF。
- 以相同样本时长下的样本总字节数作为候选体积比较代理值。
- 必须在报告中注明：样本字节数是完整输出大小的估计代理，不能保证与最终完整文件大小严格相同。

### 7.3 正式编码后独立验证

默认配置：

- 10 个独立区间。
- 每段 5 秒。
- `n_subsample=2`。
- 与 CQ 搜索阶段样本完全不重叠。
- 抽样方案和评估结果写入独立验证报告。

### 7.4 扩大抽样

触发条件：

- 验证 Mean VMAF 低于目标值。
- 验证 P5 低于 `p5_minimum`。
- 多个验证区间分数差异明显。
- 搜索阶段和验证阶段的分数差异超过配置阈值。
- 发现单个区间明显低于质量阈值。

扩大抽样默认 40 个区间（允许配置 30～50），每段 5 秒，使用 `n_subsample=1`。优先覆盖异常区间附近，并保留其他均匀覆盖位置。

### 7.5 异常终止规则

扩大抽样后仍异常：

- 不执行完整 VMAF。
- 不将任务标记为普通 `completed`。
- 保留已完成的正式输出文件，但状态标记为 `completed_with_warnings` 或 `quality_warning`。
- 生成 JSON 和 CSV 异常清单。
- 报告必须声明异常位置来自抽样，不代表已定位视频中全部失真帧。

## 8. CQ / Quality 自动搜索算法

### 8.1 默认目标

```yaml
quality:
  target_vmaf: 95.0
  tolerance: 0.3
  p5_minimum: 90.0
  p1_minimum: null
```

定义：

- `target_vmaf` 是最低 Mean VMAF 目标。
- `tolerance` 是搜索停止和目标附近精度的容差，不意味着高于目标的结果自动失败。
- `p5_minimum` 是最低通过约束。
- P1 第一版只记录，不作为强制通过门槛。

### 8.2 搜索步骤

1. 探测输入及编码器能力。
2. 读取适配器独立搜索边界。
3. 生成并冻结搜索样本清单。
4. 测试中间候选参数。
5. 对样本编码并执行快速 VMAF。
6. 依据适配器提供的质量排序坐标更新搜索区间。
7. 在达到约束、容差、最大尝试次数或异常条件时结束。
8. 从所有已测试候选中选择满足 Mean 和 P5 约束且样本体积代理值最小的候选。
9. 如果没有候选满足要求，返回 `quality_target_unreachable`，保留已测试候选中质量最好的结果，但默认不自动继续完整编码，除非用户显式启用 `--allow-best-effort`。

### 8.3 搜索异常

以下情况不得继续盲目二分：

- 质量参数改变但 VMAF 没有符合预期的方向变化。
- 相邻候选出现超出配置阈值的反向波动。
- 不同区间质量差异异常大。
- 参数边界已测试仍无法形成有效区间。
- VMAF 运行失败、帧数不匹配或 JSON 结果缺失。

处理策略：

- 尝试有限的区间复测或邻近参数验证；额外次数计入 `max_attempts`，不得无限搜索。
- 若仍无法建立可靠搜索关系，标记 `search_unstable`，记录所有候选和失败原因。
- 不能把未经充分验证的参数标记为“最优参数”。

### 8.4 搜索结果语义

“最佳参数”仅指当前固定样本、当前编码器构建和尝试预算内，所有已测试候选中满足质量约束且样本体积代理值最小的候选。不得宣称全局最优。

## 9. 完整编码与输出完整性

### 9.1 正式编码

- 使用搜索阶段选定的编码器和参数。
- 正式编码的除质量参数外，其余编码配置必须与搜索阶段一致。
- 记录完整 FFmpeg 参数列表、FFmpeg 版本、GPU / 驱动信息和输入文件指纹。
- 进程退出码非零、输出文件缺失、大小异常或无法探测均判定失败。

### 9.2 临时文件与原子完成

- 正式输出先写入与最终输出相同文件系统的临时文件，临时文件仍保留正确的容器扩展名，例如 `movie.partial.<task_id>.mkv`。
- 临时输出必须完成 FFprobe 检查和基本解码检查。
- 只有验证通过后，才通过同文件系统原子替换 / rename 转为正式文件。
- 若最终路径已存在且未指定 `--overwrite`，任务失败并保留现有文件。
- 若启用覆盖，必须先完成新文件验证，随后以可恢复方式替换旧文件；不得先删除旧文件再编码。
- 失败任务的临时文件依据配置保留用于诊断或清理。

### 9.3 输出验证

至少验证：

- 文件存在且大小大于零。
- FFprobe 可成功读取。
- 主视频流存在且 codec 与请求的编码器相符。
- 分辨率、显示宽高、像素格式、位深和帧率符合预期。
- 视频时长与输入在允许误差内。
- 音频、字幕、章节和其他配置要求保留的流数量与类型符合策略。
- 色彩元数据对比完成。
- 对输出文件开头、中间和结尾执行基本解码检查；可配置执行完整解码检查。
- 任何关键验证失败均不得把任务标记为成功。

## 10. 任务状态、缓存与故障恢复

### 10.1 状态文件

不使用 SQLite。使用：

- JSON：每个任务的状态文件。
- JSON：搜索候选缓存。
- JSONL：事件追加日志。
- CSV：批量结果和异常汇总。
- JSON：单视频详细报告。

目录建议：

```text
state/
  tasks/<task_id>.json
  cq_cache/<cache_key>.json
  events/<date>.jsonl
  locks/
temp/
  samples/<source_fingerprint>/
  encodes/<task_id>/
reports/
  summary.csv
  anomalies.csv
  anomalies/<task_id>.json
```

实际运行路径应放在用户数据目录中（通过 `platformdirs` 获得），项目仓库内的同名目录仅作为开发示意或用户显式指定的数据目录。

### 10.2 任务状态机

至少定义以下状态：

```text
queued
probing
sampling
searching
encoding
verifying
expanded_verification
completed
completed_with_warnings
quality_target_unreachable
search_unstable
failed
interrupted
cancelled
```

每次状态转换必须记录：旧状态、新状态、时间、阶段、尝试次数、原因和相关文件路径。

### 10.3 原子 JSON 写入

- 写入同目录临时文件。
- `flush` 并执行 `fsync`。
- 使用 `os.replace` 完成替换。
- 每个任务文件必须带 schema version。
- 启动时识别旧 schema 并迁移；不支持迁移时给出明确错误，不得把旧任务静默重置。

### 10.4 JSONL 事件日志

- 使用追加写入。
- 多任务写同一事件文件时必须通过锁保护，或由单一事件写入器串行写入。
- 一条事件写入失败不能悄悄丢弃；应记录错误并避免破坏原任务状态。

### 10.5 文件指纹与缓存

默认使用完整 SHA-256 文件指纹，并以流式分块方式计算，不得一次把整个大文件读入内存。

CQ 缓存键至少包含：

- 输入文件 SHA-256。
- 编码器名称和原生质量值。
- FFmpeg 版本与构建配置摘要。
- GPU 型号和驱动版本。
- 编码器参数完整摘要。
- VMAF 模型标识 / 模型文件哈希。
- VMAF 后端和滤镜能力摘要。
- 抽样清单哈希。
- 抽样预处理配置、像素格式和色彩配置。
- 程序版本与缓存 schema version。

Windows CUDA、Windows CPU 和 macOS CPU 的缓存绝不混用。缓存读取必须校验 schema 和关键字段。

### 10.6 恢复语义

- 任务状态必须在阶段开始前和阶段完成后持久化。
- 程序启动时扫描未完成任务。
- 对中断的 FFmpeg 进程，先确认 PID / 进程状态，再清理或隔离残留临时文件。
- 不能仅凭临时输出存在就认定编码完成；必须重新执行 FFprobe 和输出验证。
- 对未完成阶段默认从最近一个已验证完成的阶段恢复。
- 搜索样本和已验证候选可复用；不完整的候选文件不得进入缓存。
- Ctrl+C 应优雅终止当前 FFmpeg 子进程，保存 `interrupted` 状态，保留可安全复用的产物。

### 10.7 锁与并发

- 同一个 task_id 只能被一个工作进程执行。
- 同一个输入输出任务不能并行重复启动。
- NVIDIA 同一 GPU 默认只允许一个高负载编码 / CUDA VMAF 任务；并发能力由配置显式开放。
- batch 默认 workers=1，避免多个高负载任务争抢 NVENC 会话、显存和解码资源。
- 所有锁必须有超时、锁文件元数据和崩溃后释放策略。

## 11. FFmpeg 进程服务

统一的 `ProcessRunner` 必须实现：

- 以参数数组调用 subprocess，不使用 shell。
- 使用 `-nostdin`，避免 FFmpeg 等待交互输入。
- 使用 `-progress pipe:1` 或等价机制读取结构化进度。
- 独立处理 stdout / stderr，避免缓冲区堵塞。
- 支持超时、取消、进程组终止和终止后强制 kill。
- 保存命令参数、退出码、开始结束时间、耗时和 stderr 日志路径。
- stderr 日志应有大小限制或轮转策略。
- 对常见失败分类，例如 encoder unavailable、CUDA init failed、out of memory、invalid data、disk full、permission denied、muxer incompatible。
- 不得把 FFmpeg 的 warning 与 error 混为一谈；退出码仍是主要成功判断依据。

## 12. CLI 命令规范

程序命令：`avenc`

```bash
# 检查环境与能力
avenc doctor
avenc doctor --json

# 单文件编码
avenc encode input.mkv
avenc encode input.mkv --encoder hevc_nvenc
avenc encode input.mkv --encoder av1_nvenc
avenc encode input.mov --encoder hevc_videotoolbox
avenc encode input.mkv --target-vmaf 95
avenc encode input.mkv --dry-run

# 显式指定 VMAF 后端
avenc encode input.mkv --vmaf-backend cuda
avenc encode input.mkv --vmaf-backend cpu

# 批量处理
avenc batch ./input --output ./output
avenc batch ./input --output ./output --recursive
avenc batch ./input --encoder av1_nvenc --target-vmaf 95 --workers 1

# 恢复任务
avenc resume
avenc resume <task_id>
avenc resume --all

# 历史和任务状态
avenc history
avenc task show <task_id>

# 查看异常
avenc anomalies
avenc anomalies --export reports/anomalies.csv

# 扩大抽样检查
avenc inspect input.mkv --expanded
avenc inspect input.mkv --start 00:12:35 --duration 10
```

要求：

- 所有命令提供 `--help`。
- CLI 错误返回非零 exit code。
- `--json` 模式只向 stdout 输出机器可读 JSON；进度和诊断写 stderr 或日志。
- `--dry-run` 输出将执行的阶段、检测到的能力、计划参数和文件路径，但不创建正式输出、不改变任务状态。
- batch 遍历必须避免把 output、temp、state、reports 目录中的输出文件重新作为输入。
- 支持 Windows 路径、空格、Unicode 文件名和长路径；不得假定路径可通过 shell 安全处理。

## 13. 默认配置

AI 必须实现带 schema 验证的 `config.yaml`。建议初始值如下：

```yaml
platform:
  auto_detect: true

quality:
  target_vmaf: 95.0
  tolerance: 0.3
  p5_minimum: 90.0
  p1_minimum: null

sampling:
  segment_duration: 5
  initial_subsample: 2
  expanded_subsample: 1
  verification_segments: 10
  expanded_segments: 40
  min_segment_gap: 10
  deterministic: true

search:
  algorithm: bounded_binary_search
  max_attempts: 8
  cache_enabled: true
  allow_best_effort: false
  monotonicity_tolerance: 1.0

vmaf:
  model: "version=vmaf_v0.6.1"
  windows_default_backend: cuda
  macos_default_backend: cpu
  allow_explicit_cpu_on_windows: true
  allow_implicit_pixel_depth_conversion: false

nvidia:
  enabled: true
  hevc:
    encoder: hevc_nvenc
    initial_cq: 24
    min_cq: 10
    max_cq: 45
    preset: p7
    tune: hq
    rc: vbr
    multipass: fullres
    spatial_aq: true
    temporal_aq: true
    aq_strength: 8
    rc_lookahead: 32
  av1:
    encoder: av1_nvenc
    initial_cq: 30
    min_cq: 10
    max_cq: 55
    preset: p7
    tune: hq
    rc: vbr
    multipass: fullres
    spatial_aq: true
    temporal_aq: true
    aq_strength: 8
    rc_lookahead: 32
  acceleration:
    nvdec: true
    libvmaf_cuda: true
    scale_cuda: true
    scale_npp: auto

apple_silicon:
  enabled: true
  hevc:
    encoder: hevc_videotoolbox
    initial_quality: 60
    min_quality: 30
    max_quality: 90
    tag_mp4: hvc1
  acceleration:
    videotoolbox_decode: auto
    videotoolbox_scale: auto
    libvmaf_cpu: true

verification:
  mode: adaptive
  full_vmaf: false
  output_anomaly_list: true
  verify_output_decode: true
  decode_check_positions: [0.0, 0.5, 0.95]

storage:
  format: json
  event_format: jsonl
  report_formats: [csv, json]
  keep_failed_temp: true

execution:
  default_workers: 1
  gpu_tasks_per_device: 1
  process_timeout_seconds: null
  minimum_free_space_gb: 2
  overwrite: false
```

配置数值是第一版开发基准，所有平台能力仍以实际检测和 smoke test 为准。

## 14. 项目目录结构

建议采用 `src` 布局：

```text
AdaptiveVMAFEncoder/
├── pyproject.toml
├── README.md
├── README_WINDOWS.md
├── README_MACOS.md
├── config.example.yaml
├── src/
│   └── avenc/
│       ├── __init__.py
│       ├── __main__.py
│       ├── cli/
│       │   ├── app.py
│       │   ├── commands.py
│       │   └── output.py
│       ├── core/
│       │   ├── orchestrator.py
│       │   ├── scanner.py
│       │   ├── probe.py
│       │   ├── sampler.py
│       │   ├── cq_search.py
│       │   ├── quality_evaluator.py
│       │   ├── verifier.py
│       │   ├── anomaly_detector.py
│       │   └── batch_manager.py
│       ├── encoders/
│       │   ├── base.py
│       │   ├── hevc_nvenc.py
│       │   ├── av1_nvenc.py
│       │   └── hevc_videotoolbox.py
│       ├── evaluators/
│       │   ├── base.py
│       │   ├── libvmaf_cpu.py
│       │   └── libvmaf_cuda.py
│       ├── acceleration/
│       │   ├── capability_detector.py
│       │   ├── cuda.py
│       │   └── videotoolbox.py
│       ├── services/
│       │   ├── process_runner.py
│       │   ├── ffmpeg.py
│       │   ├── ffprobe.py
│       │   ├── json_store.py
│       │   ├── event_logger.py
│       │   ├── file_lock.py
│       │   ├── fingerprint.py
│       │   └── output_manager.py
│       ├── models/
│       │   ├── task.py
│       │   ├── media_info.py
│       │   ├── encode_config.py
│       │   ├── quality_result.py
│       │   ├── sampling.py
│       │   └── report.py
│       └── reports/
│           ├── csv_report.py
│           └── json_report.py
└── tests/
    ├── unit/
    │   ├── test_cq_search.py
    │   ├── test_quality_adapters.py
    │   ├── test_sampling.py
    │   ├── test_vmaf_stats.py
    │   ├── test_task_state.py
    │   ├── test_cache.py
    │   └── test_file_lock.py
    ├── integration/
    │   ├── test_ffmpeg_process.py
    │   ├── test_probe_and_encode.py
    │   ├── test_vmaf_cpu.py
    │   └── test_resume.py
    └── hardware/
        ├── test_nvenc.py
        ├── test_cuda_vmaf.py
        └── test_videotoolbox.py
```

运行时 `state`、`temp` 和 `reports` 默认放在用户数据目录，不应默认写入只读安装目录。

## 15. 最终开发阶段与验收标准（重写）

每个阶段必须同时交付代码、测试和使用说明。阶段完成不以“文件已创建”为标准，而以可执行验收结果为标准。

### 阶段 0：仓库基线与工程骨架

开发内容：

- 建立 Python 包、`pyproject.toml`、CLI 入口、配置模型、日志和测试框架。
- 确立错误类型、退出码、数据模型和目录路径策略。
- 建立 Windows / macOS CI 基础任务。

验收标准：

- `pip install -e .` 成功。
- `avenc --help` 成功。
- `avenc doctor --json` 至少能输出可解析的基础环境 JSON。
- Ruff、mypy、pytest 能运行。
- Windows 和 macOS CI 通过纯 Python 单元测试。

### 阶段 1：FFmpeg / FFprobe 与环境诊断

开发内容：

- 统一 ProcessRunner。
- FFprobe 媒体信息解析。
- 检查 FFmpeg、FFprobe 路径、版本、构建能力、编码器、解码器和滤镜。
- GPU、驱动、VideoToolbox 与 VMAF 能力检测。

验收标准：

- FFmpeg 不存在时输出明确错误，不发生 traceback 泄漏。
- 不支持的编码器显示 unavailable，并给出原因。
- Windows NVIDIA 可以分别判断 HEVC NVENC、AV1 NVENC、NVDEC、CUDA 滤镜和 CUDA VMAF。
- macOS 可以确认 ARM64、HEVC VideoToolbox、QScale 实际可用性和 CPU VMAF。
- 通过真实 2～5 秒片段执行对应编码 / 解码 / VMAF smoke test；不能只依赖 `-encoders` 文本。
- `doctor --json` 输出有稳定 schema，退出码能区分正常、部分支持与严重缺失。

### 阶段 2：单文件正式编码

开发内容：

- 完成三个编码器适配器。
- 实现音频 / 字幕 / 章节 / 元数据流策略。
- 实现临时输出、FFprobe 检查、解码检查和原子完成。

验收标准：

- 在相应真实硬件上成功生成 HEVC NVENC、AV1 NVENC 和 VideoToolbox HEVC 文件。
- 输出主视频 codec、尺寸、帧率、位深和色彩元数据符合配置。
- 默认 copy 的音频和字幕流按策略保留。
- 输入文件哈希在编码前后保持不变。
- 输出文件存在但无法探测、无法解码或 stream mapping 不完整时必须失败。
- 已存在的输出文件默认不被覆盖。
- 支持空格、中文、Unicode 和 Windows 长路径。

### 阶段 3：VMAF 评估与样本生成

开发内容：

- CPU libvmaf 和 CUDA libvmaf 独立实现。
- `n_subsample` 配置。
- 时间轴校验、像素格式检查和 VMAF JSON 解析。
- 固定样本清单、样本缓存和指纹。

验收标准：

- CPU VMAF 在支持环境中成功输出逐帧结果与汇总。
- CUDA VMAF 在支持的 NVIDIA 环境中成功使用 CUDA frames。
- 输入像素格式不支持时产生明确错误，不静默降位深或切换后端。
- 两个输入帧数或时间轴不兼容时不能生成伪造分数。
- 相同输入指纹和配置重复运行，样本清单完全一致。
- `n_subsample=2` 和 `n_subsample=1` 均有测试。

### 阶段 4：CQ / Quality 搜索

开发内容：

- 有边界搜索算法。
- 编码器质量方向适配。
- 候选样本编码、VMAF 评分、缓存和候选排序。
- 搜索异常与无解状态。

验收标准：

- 用合成测试数据验证 NVENC 与 VideoToolbox 两种相反数值方向。
- 搜索过程始终限制在参数边界内。
- 相同候选不重复编码；缓存键变化时正确失效。
- 满足质量约束的候选中选出样本体积代理值最小者。
- 无候选满足目标时输出 `quality_target_unreachable`。
- 非单调结果触发异常分支，不得假称得到最优值。
- 搜索尝试次数不超过配置上限。

### 阶段 5：正式编码后独立验证与异常报告

开发内容：

- 独立验证样本生成。
- Mean / P5 / P1 和分段统计。
- 扩大抽样。
- 异常 JSON / CSV 报告。

验收标准：

- 验证样本不与搜索样本重叠。
- Mean、P5、P1 按文档定义的统计口径计算。
- 正常样本通过时状态为 `completed`。
- 触发异常时扩大到配置的 30～50 个区间，默认 40 个，使用 `n_subsample=1`。
- 扩大抽样仍异常时状态为 `completed_with_warnings` / `quality_warning`。
- 不论正常或异常路径，程序都不启动全片 VMAF。
- JSON 与 CSV 至少包含输入输出路径、编码器、质量参数、目标分数、验证分数、异常时间段、异常原因和抽样覆盖范围。

### 阶段 6：任务持久化、恢复和批量处理

开发内容：

- JSON 任务状态、JSONL 事件、文件锁和缓存。
- 状态机、恢复流程、Ctrl+C 处理。
- 批量调度与 GPU 设备锁。

验收标准：

- 在探测、搜索、正式编码和验证阶段分别模拟中断。
- 重启后只从最近一个已验证阶段恢复。
- 不完整临时文件不进入成功缓存。
- 两个进程同时启动同一任务时只有一个取得执行权。
- JSON 写入中断不会损坏之前的有效状态文件。
- 批量任务单个失败不会导致其他任务状态丢失。
- GPU 默认并发限制生效。

### 阶段 7：发布准备与完整验收

开发内容：

- README、Windows / macOS 安装说明、配置示例、错误码说明和排障文档。
- 生成版本号、依赖清单和最小运行示例。
- 汇总硬件验收记录。

最终验收标准：

- 双平台 CLI 可安装、启动、诊断和执行完整单文件流程。
- 三种目标编码器在对应真实硬件上完成正式编码。
- VMAF 对应后端能按策略运行，格式不兼容时能正确失败。
- 自动搜索、独立验证、扩大抽样和异常报告闭环完成。
- 任务可中断、可恢复，原始文件和已有最终输出不被意外破坏。
- 批量任务可继续处理其他文件并生成汇总。
- 单元测试、集成测试和可运行硬件测试均有报告。
- README 能让没有阅读源代码的用户完成安装、doctor、单文件编码、批量编码和任务恢复。

## 16. 最终技术选型与实施建议（重写）

### 16.1 P0：第一版必须实现

1. Python 3.11+、Typer、Pydantic v2、PyYAML、Rich。
2. FFmpeg / FFprobe 统一进程管理和诊断。
3. Windows：HEVC NVENC、AV1 NVENC、NVDEC、CUDA VMAF。
4. macOS：HEVC VideoToolbox、CPU libvmaf。
5. 编码器专属参数适配器与有边界的自适应搜索。
6. 固定初始样本、独立验证样本、异常扩大抽样。
7. JSON 任务状态、JSONL 事件、缓存、锁、恢复。
8. 临时输出、输出探测、解码检查和原子完成。
9. CSV / JSON 汇总与异常报告。
10. 双平台测试、完整 README 和错误码。

### 16.2 P1：完成 P0 后再加入

- `scale_cuda`：只有在实测需要且能力检测通过时启用。
- `scale_npp`：作为可选加速，不成为默认硬依赖。
- NVENC Lookahead：先基准测试，再确定默认是否开启。
- Spatial AQ / Temporal AQ：按编码器能力检测启用，并在报告记录。
- 更精细的 NVDEC / CUVID 指定：仅对明确收益的设备和格式开放。
- 多任务 GPU 调度优化：先保证串行稳定，再逐步增加受控并发。

### 16.3 P2：后续版本扩展

- libplacebo 色彩和 HDR 工作流。
- 更智能的场景检测与内容类型分类。
- 根据历史样本建立质量参数预测模型。
- 不同视频类型的抽样密度自动优化。
- 更丰富的 HDR10 / HLG 元数据校验。
- 可选软件编码器作为用户显式启用的兼容性扩展，但不改变第一版平台承诺。

### 16.4 不建议第一版做的事情

- 不要把 NVENC、NVDEC、CUDA VMAF 和所有 CUDA 滤镜塞入一条巨大 FFmpeg 命令。
- 不要引入 SQLite（本项目已明确采用 JSON / JSONL）。
- 不要为了提高并发而默认同时启动多个 GPU 编码任务。
- 不要把所有视频强制转换为统一的 8-bit yuv420p。
- 不要将搜索样本分数描述成全片实际 VMAF。
- 不要将 VideoToolbox 质量值和 NVENC CQ 当成同一尺度。
- 不要用文件存在或进程退出码单独判定编码成功。
- 不要把“输出异常列表”误写成“已定位全部异常帧”。

### 16.5 关键工程原则

采用“能力探测 + 模块化组合 + 明确失败”的方式：

- 编码模块只负责对应编码器。
- 解码模块只负责解码能力和帧输出。
- VMAF 模块只负责评估与统计。
- 预处理模块只负责明确授权的像素格式适配。
- 搜索模块只负责候选参数管理和搜索决策。
- 调度模块负责阶段编排、重试、锁和恢复。
- 输出模块负责流映射、临时文件和原子完成。

任一可选 GPU 滤镜不可用时，不得导致整体架构无法启动；必须按配置选择可接受路径或清楚失败。

## 17. 测试策略与硬件验收矩阵

### 17.1 单元测试

至少覆盖：

- 参数范围和方向映射。
- 二分搜索边界、停止条件、非单调异常和无解情形。
- 抽样位置确定性、边界视频时长和片段去重。
- VMAF JSON 解析、逐帧统计和百分位数规则。
- 缓存键完整性和失效。
- 任务状态机合法转换。
- 原子 JSON 写入和文件锁。
- Windows / macOS 路径与 Unicode 文件名。
- CSV / JSON 报告字段。

### 17.2 集成测试

- 若本机有 FFmpeg，生成短测试视频，验证 probe、编码、输出探测和基本解码。
- CPU VMAF 测试使用明确可用的 CPU libvmaf 构建。
- 进程层测试覆盖非零退出码、超时、进程取消、stdout / stderr 大量输出和缺少输出文件。
- 恢复测试通过在每个任务阶段人为终止进程完成。

### 17.3 硬件测试

| 测试环境 | 必须验证 |
|---|---|
| Windows + 支持 NVENC 的 NVIDIA GPU | HEVC NVENC 编码、NVDEC 解码、CUDA VMAF |
| Windows + 支持 AV1 NVENC 的 NVIDIA GPU | AV1 NVENC 编码、AV1 解码、CUDA VMAF |
| Windows + 只有 HEVC NVENC 的 GPU | HEVC 可用、AV1 正确显示 unavailable |
| macOS Apple Silicon | HEVC VideoToolbox、QScale 实际质量模式、CPU VMAF、软件解码回退 |

CI 环境没有真实 GPU 时，不得伪称硬件测试通过；可以通过模拟测试和静态检查，但硬件验收状态必须标记为 `not_run`。

### 17.4 测试素材

建立固定测试素材集，至少包括：

- 8-bit SDR H.264 输入。
- 8-bit SDR HEVC 输入。
- 10-bit HEVC SDR 或 HDR 输入。
- VFR 输入。
- 多音轨或带字幕输入。
- 带章节和 metadata 的输入。
- 短于默认抽样窗口的视频。
- 文件名含空格和 Unicode 的输入。
- 可触发不支持像素格式或解码失败的素材。

测试素材需明确记录来源、许可与 SHA-256。不得将未经许可的商业视频放入仓库。

## 18. 风险清单与默认处理策略

| 风险 | 默认处理 |
|---|---|
| FFmpeg 缺少 NVENC / VideoToolbox | doctor 报告不可用；编码命令失败 |
| NVENC 选项受 SDK / 驱动限制 | 参数能力检测失败即停止，不静默删除参数 |
| NVIDIA GPU 不支持 AV1 | AV1 显示 unavailable，不影响 HEVC 能力 |
| `libvmaf_cuda` 缺失 | 默认 CUDA 路径明确失败；用户可显式指定 CPU 后端 |
| CUDA VMAF 像素格式不支持 | 不降位深，返回明确格式错误；可显式使用 CPU VMAF |
| 10-bit / HDR 色彩特征 | 不自动转 8-bit，不自动 tone-map；走兼容后端或拒绝 |
| VideoToolbox QScale 不支持 | 停止质量模式，不改用其他 rate control |
| VMAF 时间轴不匹配 | 不输出分数，标记评估前置条件失败 |
| 搜索结果非单调 | 有限复测，仍异常则 `search_unstable` |
| 正式编码中断 | 保存任务状态，临时文件隔离，支持恢复 |
| 磁盘空间不足 | 编码前检查，过程中错误时保留输入和原输出 |
| 目标输出已存在 | 默认拒绝覆盖 |
| 批量中一个文件失败 | 隔离该任务，继续其他任务，最终汇总失败数 |
| JSON / JSONL 写入异常 | 原子状态文件保护，日志写入失败不得假报成功 |
| 用户强制退出 | 尽力终止 FFmpeg，记录 interrupted，不把未验证输出标记为完成 |

## 19. 最终交付物

AI 完成后必须交付：

1. 完整 Python 源代码，不得存在空壳模块。
2. `pyproject.toml` 与可复现安装说明。
3. `config.example.yaml`。
4. `README.md`、`README_WINDOWS.md`、`README_MACOS.md`。
5. 完整单元测试、集成测试与硬件测试入口。
6. `avenc doctor`、`encode`、`batch`、`resume`、`history`、`task show`、`anomalies`、`inspect` 命令。
7. 结构化日志、JSON 任务状态、搜索缓存、CSV / JSON 报告。
8. 一份示例 `doctor --json` 输出。
9. 一份使用短测试视频执行的端到端示例结果。
10. 明确列出尚未通过真实硬件验证的功能，不得将模拟测试写成实机通过。

## 20. AI 完工判定

只有同时满足以下条件，才可宣称第一版完成：

- 三种目标编码器都有可运行的真实实现，而不只是参数字符串模板。
- 两种 VMAF 后端都能实际运行，并能正确识别不兼容输入。
- CQ / Quality 搜索具有边界、停止条件、非单调处理和无解状态。
- 搜索、正式编码、独立验证和异常扩大抽样形成完整闭环。
- JSON / JSONL 状态管理、缓存、锁和恢复经过中断测试。
- 输出文件完成探测与解码验证后才会提交为正式文件。
- 原始文件、已存在的输出和不相关任务不会被意外修改。
- 单元与集成测试通过；真实硬件测试结果如实记录。
- 安装、运行、排障和恢复说明足以让新用户独立使用。

**最终产品定义：** Adaptive VMAF Encoder 是面向 Windows NVIDIA 与 macOS Apple Silicon 的本地批量自适应视频编码工具。它通过平台原生硬件编码器、编码器专属参数适配、固定抽样 VMAF 搜索和独立验证，在可控计算成本下尽可能达到用户设定的感知质量目标；通过任务状态持久化、临时文件验证、原子输出、锁和恢复机制，确保长时间批量处理中的数据安全与可恢复性。

---

## 官方技术参考

以下文档用于核实 FFmpeg / Apple 当前能力；AI 实现时仍必须执行本机能力检测，不能仅依据文档推断当前用户机器可用。

- FFmpeg Filters — `libvmaf` / `libvmaf_cuda`：https://www.ffmpeg.org/ffmpeg-filters.html
- FFmpeg Codecs — NVENC options：https://ffmpeg.org/ffmpeg-codecs.html
- FFmpeg `scale_vt` filter：https://www.ffmpeg.org/ffmpeg-all.html
- FFmpeg VideoToolbox encoder source：https://ffmpeg.org/doxygen/trunk/videotoolboxenc_8c_source.html
- Apple `kVTCompressionPropertyKey_Quality`：https://developer.apple.com/documentation/videotoolbox/kvtcompressionpropertykey_quality
- Netflix VMAF tools：https://github.com/Netflix/vmaf

