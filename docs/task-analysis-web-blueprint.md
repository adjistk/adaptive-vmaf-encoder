# 任务 JSON 分析可视化网页设计蓝图

## 1. 背景与目标

`avenc` 每次编码都会把完整任务状态写入
`<data_dir>/state/tasks/<task_id>.json`（字段定义见 `src/avenc/models/task.py`）。
该文件已经包含结论、时间线、搜索候选、编码命令、输出校验、两轮质量验证与异常清单，
但目前只能靠人工读 JSON 或零散的 CLI 子命令查看。

本蓝图定义一个**离线、只读、零新增第三方依赖**的任务分析网页：

- 输入：一个或多个任务 JSON（默认扫描 `state/tasks/*.json`），可选读取配套报告与事件日志。
- 输出：单个自包含 HTML 文件（CSS/JS/数据全部内联），可直接用浏览器打开，也可交给静态服务器托管。
- 目标读者：需要复盘批量编码结果、定位失败原因、评估质量/码率取舍的开发者与使用者。
- 非目标：不在网页里触发编码、不修改任务状态、不替代 `avenc` 既有 CLI 与报告文件。

## 2. 数据契约

### 2.1 数据源

| 来源 | 路径 | 用途 | 优先级 |
|---|---|---|---|
| 任务状态 | `<data_dir>/state/tasks/<task_id>.json` | 唯一必需输入，所有核心分析都来自它 | P0 |
| 任务报告 | `<data_dir>/reports/tasks/<task_id>.json` | 与状态文件同源，用于交叉校验 | P2 |
| 异常清单 | `<data_dir>/reports/anomalies/<task_id>.json` | 与 `anomalies` 字段同源 | P2 |
| 事件流 | `<data_dir>/state/events/YYYY-MM-DD.jsonl` | 更细的阶段事件与时间戳 | P2 |

路径解析复用 `avenc.paths.AppPaths.default()`，支持 `--data-dir` / `AVENC_DATA_DIR` 覆盖。

### 2.2 字段到分析维度的映射

| 分析维度 | 任务 JSON 字段 | 派生指标 |
|---|---|---|
| 结论 | `status`、`error{code,message,hint}`、`warnings[]`、`stats.satisfiable` | 状态分类（成功/带告警/失败/其他终态）、错误码 |
| 时间线 | `transitions[]`、`created_at`、`updated_at`、`elapsed_seconds`、`attempts` | 每个阶段的起止时间与耗时（相邻 transition 时间差）、耗时占比、重试次数 |
| 输入信息 | `input_path`、`input_info`、`config_snapshot` | 分辨率、编码、像素格式、帧率、时长、流数量、质量阈值 |
| 抽样覆盖 | `sample_plan`、`verification_plan`、`expanded_plan` | 片段数、抽样总时长、覆盖率 = 抽样时长 / 输入时长 |
| 质量搜索 | `search_result` | 候选 Q 序列（mean/p5/p1/码率/字节/是否缓存/失败原因）、是否命中目标、搜索耗时、`bounds`、`search_verify_diff` |
| 正式编码与校验 | `full_encode_command`、`output_validation`、`stats.encoder_preflight`、`stats.commit` | 各项布尔校验是否全部通过、`failures[]`、解码检查位置与结果、命令参数列表 |
| 独立验证 | `verification_result`、`expanded_result` | 聚合 mean/p5/p1、逐段 VMAF、`trigger_reasons`、`passed`、异常数、与目标的差值 |
| 异常 | `anomalies[]`、`anomaly_report_path` | 按 `stage` 与原因代码聚合、异常片段位置分布 |
| 命令 | `full_encode_command`、`output_validation.decode_checks[].command` | 命令展示与复制 |

### 2.3 派生指标口径（必须与核心代码一致）

- **阶段耗时**：第 i 条 transition 的 `to_status` 表示进入的阶段，其耗时 = 第 i+1 条 transition 的时间戳 − 第 i 条时间戳；最后一条按 `updated_at` 计算（通常接近 0）。
- **时间戳**：任务 JSON 全部为 UTC（`+00:00`），前端统一换算为本地时间展示，并保留原始值提示。
- **搜索约束**：`config_snapshot.quality.target_vmaf`（默认 95）、`p5_minimum`（默认 90）、`tolerance`（默认 0.3）；候选是否通过直接读候选自身的 `passed` 与 `fail_reasons`，不在前端重算。
- **验证约束**：直接读 `verification_result.passed` / `expanded_result.passed` 与 `trigger_reasons`，不在前端重算。
- **帧数**：`manifest.segments[].frame_count` 是片段原始帧数；`aggregate.frame_count` 是参与评分的帧数（受 `n_subsample` 影响）。
- **`satisfiable`**：沿用 `reports.py` 的保守口径，独立验证不通过即视为不满足。

## 3. 页面信息架构

### 3.1 总览区（左侧栏 + 顶部 KPI）

- 顶部 KPI：任务总数、`completed`、`completed_with_warnings`、`failed`、其他终态数量。
- 左侧任务列表：文件名（`input_path` 的 basename）、状态徽标、选定质量值 Q、关键 VMAF；支持按状态筛选与关键字搜索。
- 选中任务后右侧进入详情视图；URL hash 记录选中任务（`#task=<task_id>`），便于分享定位。

### 3.2 任务详情区（自上而下）

1. **结论卡片**：状态徽标、任务 ID、输入/输出路径、编码器与 Q 值、总耗时；若有 `error` 显示错误码/消息/建议，若有 `warnings` 显示告警条。
2. **KPI 卡片**：搜索 mean VMAF、验证 mean VMAF、扩抽 mean VMAF（缺失显示「未执行」）、选定 Q、平均码率（kbps）、总耗时、验证触发原因数。
3. **阶段时间线**：横向堆叠条展示各阶段耗时占比，下方表格列出阶段、原因、开始/结束时间、耗时。
4. **质量搜索过程**：
   - 折线/散点图：X 轴为 Q，Y 轴为 VMAF；两条序列为 mean 与 p5，标注目标线（`target_vmaf`）与下限线（`p5_minimum`），选中候选高亮，悬停显示码率/字节/耗时。
   - 候选明细表：Q、mean、p5、p1、码率、样本大小、是否通过、是否缓存、失败原因。
5. **独立验证对比**：`verification` 与 `expanded_verification` 两张卡片，展示 mean/p5/p1 与阈值对照、`passed`、`trigger_reasons`、`search_verify_diff`、耗时；下方为逐段 VMAF 柱状图（支持在 verification / expanded 之间切换），柱子按阈值着色。
6. **异常清单**：按 `stage` 与原因代码聚合的计数，以及明细表（阶段、片段序号、起止时间、mean/p5/p1、原因、n_subsample）。
7. **编码与输出校验**：`encoder_preflight`、`commit`、`checks` 布尔项网格（失败项高亮）、`failures[]`、解码检查列表。
8. **命令面板**：`full_encode_command` 以可复制文本展示；解码检查命令折叠展示。
9. **原始数据**：可折叠的原始任务 JSON（用于深度排查）。

### 3.3 空态与边界

- `expanded_result` 为 `null`：展示「未执行 / 无结果」，不视为通过。
- 搜索未执行或候选为空：搜索区显示空态。
- 任务 JSON 损坏或缺少字段：单任务降级展示，不阻塞其它任务。

## 4. 视觉与图表规范

- 主题：浅色背景（`#f8fafc`），卡片白底圆角阴影；等宽字体用于命令与 ID。
- 状态色：成功绿 `#16a34a`、告警琥珀 `#d97706`、失败红 `#dc2626`、中性灰 `#64748b`。
- VMAF 着色：`>= target` 绿色，`>= p5_minimum` 琥珀，否则红色；缺失值灰色。
- 图表实现：原生 SVG（由 `static/app.js` 生成），不引入任何 CDN 资源，保证离线可用。
- 响应式：宽度 < 960px 时侧栏折叠为顶部横向列表。

## 5. 技术架构

### 5.1 方案选型

| 方案 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| A. 静态生成单文件 HTML | 零新增依赖、离线可开、可归档/分享、与现有 CLI 风格一致 | 数据更新需重新生成 | **采用** |
| B. 本地 FastAPI + 前端 | 实时刷新、可交互筛选 | 新增服务与依赖、生命周期管理复杂 | 预留为 P2 演进 |

### 5.2 模块划分

```
src/avenc/viewer/
├── __init__.py        # 导出 build_report_html / load_tasks 等公共入口
├── analyze.py         # 纯函数：任务 JSON dict -> 标准化分析模型（无 IO）
├── render.py          # 读取模板与静态资源，内联数据并写出单文件 HTML
├── cli.py             # 命令行入口：--data-dir / --tasks-dir / --task / --output
├── __main__.py        # python -m avenc.viewer
├── templates/
│   └── report.html    # 单页骨架，含 __TITLE__/__CSS__/__DATA__/__JS__ 占位符
└── static/
    ├── app.css        # 样式
    └── app.js         # 渲染与 SVG 图表逻辑（读取 window.__TASK_ANALYSIS__）
```

### 5.3 数据流

```
state/tasks/*.json
      │  load_tasks()  (JSON 解析 + 容错)
      ▼
analyze_task(raw) ──► 分析模型（dict，可 JSON 序列化）
      │  analyze_tasks()
      ▼
render.build_report_html(model) ──► 读取模板/静态资源 ──► 内联 __DATA__ ──► output.html
```

### 5.4 分析模型 Schema（节选）

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-22T05:30:00+00:00",
  "summary": {"total": 3, "completed": 0, "completed_with_warnings": 1, "failed": 2, "other": 0},
  "tasks": [
    {
      "task_id": "t_...",
      "status": "failed",
      "input_name": "HNDS-081-LTX.mp4",
      "error": {"code": "vmaf_frame_count_mismatch", "message": "...", "hint": "..."},
      "warnings": [],
      "quality": {"target_vmaf": 95.0, "tolerance": 0.3, "p5_minimum": 90.0, "p1_minimum": null},
      "input": {"duration": 600.7, "width": 1920, "height": 1080, "pix_fmt": "yuv420p10le", "fps": 29.97},
      "phases": [{"phase": "probing", "duration_seconds": 0.2, "reason": "materialize reference samples"}],
      "search": {"status": "found", "attempts": 6, "max_attempts": 8, "selected_quality": 54.0,
                 "candidates": [{"quality_value": 45.0, "mean_vmaf": 90.36, "p5_vmaf": 86.06,
                                 "avg_bitrate_kbps": 1367.8, "passed": false}]},
      "verification": {"passed": false, "mean_vmaf": 96.24, "trigger_reasons": ["..."],
                       "segments": [{"index": 0, "mean_vmaf": 91.86}]},
      "expanded": null,
      "anomalies": {"total": 5, "groups": [{"stage": "verification", "code": "segment_mean_below_target", "count": 5}],
                    "items": []},
      "output_validation": {"checks_ok": true, "failures": [], "decode_checks": []},
      "commands": {"full_encode": ["ffmpeg", "..."]},
      "raw": {}
    }
  ]
}
```

## 6. 命令行约定

主 CLI 入口：

```bash
# 默认扫描用户数据目录 state/tasks/*.json，输出到当前目录
avenc report web -o avenc-tasks.html

# 指定数据目录 / 只分析指定任务 / 机器可读输出
avenc --data-dir "/Users/lin/Library/Application Support/avenc" report web -o report.html
avenc report web --task t_xxx --task t_yyy -o report.html
avenc report web -o report.html --json
```

独立模块入口（等价，适合不经过主 CLI 的场景）：

```bash
python -m avenc.viewer -o avenc-tasks.html
python -m avenc.viewer --tasks-dir /path/to/tasks --task t_xxx -o report.html
```

## 7. 实施阶段与验收标准

| 阶段 | 内容 | 验收标准 |
|---|---|---|
| P0（本脚手架已实现） | 分析模型 + 单文件 HTML（总览、时间线、搜索曲线、验证对比、逐段柱状图、异常表、校验、命令、原始 JSON）+ `avenc report web` 子命令 | 对 3 个真实任务生成页面，浏览器打开无控制台错误，数值与任务 JSON 一致 |
| P1 | 多任务对比视图、阶段耗时堆叠对比、异常 CSV 导出 | 对比表可排序；导出文件可被表格软件打开 |
| P2 | 读取 events jsonl 细化事件时间线、异常报告交叉校验、可选 FastAPI 实时模式 | 事件时间线与 transitions 一致；服务模式可增量刷新 |

## 8. 风险与边界

- **大文件**：任务 JSON 可达上百 KB，多任务内联后 HTML 体积增大；P0 直接内联，P1 可改为外置 JSON + fetch（需 http 服务）。
- **安全**：任务内容来自本地可信文件，但前端仍对所有字符串做 HTML 转义，数据注入用 `<` → `\u003c` 转义避免提前闭合 `<script>`。
- **口径一致**：前端只做展示，不重新判定 `passed`/`satisfiable`；阈值线仅作参考，判定结论以任务 JSON 字段为准。
- **采样局限**：异常位置来自抽样，页面必须保留 `notes` 提示，避免被误读为全片定位。
