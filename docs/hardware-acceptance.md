# 硬件验收记录

本文件如实记录各平台与硬件的实际验证状态。**没有在真实硬件上执行的项目会明确标记为 `not_run`，不会用模拟测试冒充实机通过。**

## 已验证环境

| 项目 | 值 |
|---|---|
| 日期 | 2026-12-21 |
| 操作系统 | Windows（`sys_platform=win32`, `machine=amd64`） |
| GPU | NVIDIA GeForce RTX 4070 SUPER，驱动 `621.47`，显存 12282 MB |
| FFmpeg | `8.1.2-full_build-www.gyan.dev`（含 `libx264`、`libx265`、`nvenc`、`libvmaf`；**不含** `libvmaf_cuda`） |
| Python | 3.12.10（venv） |
| 平台判定 | `platform_type = windows_nvidia` |

## 验收矩阵与结果

| 测试项 | 状态 | 证据 / 说明 |
|---|---|---|
| Windows + NVIDIA：HEVC NVENC 编码 | **PASS** | `avenc doctor --json` 中 `hevc_nvenc.available=true`，真实 2s 短片段 smoke test 通过；`tests/hardware/test_nvenc.py::test_nvenc_adapters_generate_valid_outputs` 生成并复核 HEVC 输出；集成 `encode` 完整闭环（搜索、正式编码、VMAF、输出探测与解码检查）通过 |
| Windows + NVIDIA：AV1 NVENC 编码 | **PASS** | `av1_nvenc.available=true`，smoke test 与适配器真实输出测试通过（`codec_name=av1`） |
| Windows + NVIDIA：NVDEC / CUDA HW 能力检测 | **PASS** | `cuda.cuda_hwaccel=true`，检测到 `hevc_cuvid` / `av1_cuvid` / `h264_cuvid`，`nvdec_available=true` |
| Windows + NVIDIA：`scale_cuda` 能力检测 | **PASS**（检测通过；P1 可选路径，未作为默认必需依赖） | `cuda.scale_cuda_available=true`；`scale_npp_available=false` 已如实报告 |
| Windows + NVIDIA：CUDA VMAF（`libvmaf_cuda`） | **not_run**（代码已修正 FFV1 参考样本兼容路径，待带 `libvmaf_cuda` 的 FFmpeg 实机复验） | 当前 FFmpeg 构建不包含 `libvmaf_cuda` 滤镜。`avenc doctor` 明确报告 `cuda` 后端不可用（`vmaf_cuda_unavailable`）并返回部分支持退出码 10；未静默回退。CUDA 评估器现按每个输入的实际 codec 选择解码链：NVDEC 支持的 codec 走 `-hwaccel cuda`，FFV1 等 NVDEC 不支持的参考样本走软件解码 + `hwupload_cuda` 进入 CUDA frames（本机已用 FFmpeg 实测该滤镜图可用）。硬件测试入口 `tests/hardware/test_cuda_vmaf.py` 新增 `test_cuda_vmaf_ffv1_reference_uses_software_upload`，在带 `libvmaf_cuda` 的构建上同时验证 smoke 与真实 FFV1 参考路径 |
| Windows + NVIDIA：CPU libvmaf 显式后端 | **PASS** | 使用 `--vmaf-backend cpu` 显式指定（非静默切换）；`tests/integration/test_vmaf_cpu.py` 真实 `libvmaf` 测试（`n_subsample=1/2`、逐帧 JSON、时间轴/像素格式拒绝）通过；全部端到端集成测试基于该后端 |
| Windows + NVIDIA：GPU 设备锁与显存并发控制（单卡单槽） | **PASS** | `tests/hardware/test_nvenc.py::test_gpu_device_lock_serializes_tasks` 验证第二个任务被阻塞、取消时返回 `interrupted` |
| Windows：仅有 HEVC NVENC、不支持 AV1 的 GPU | **not_run** | 当前机器同时支持 HEVC 与 AV1；能力检测与报告逻辑已实现（不可用编码器必须给出结构化原因），但未在真实老卡上验证 |
| macOS Apple Silicon：HEVC VideoToolbox 编码 | **not_run** | 当前验证环境无 macOS ARM64 硬件。代码、能力检测（含 QScale 选项检测、`-tag:v hvc1` 仅用于 MP4/MOV）、smoke test 与真实输出测试入口 `tests/hardware/test_videotoolbox.py` 已实现 |
| macOS Apple Silicon：QScale 质量模式 | **not_run** | 同上；若 `hevc_videotoolbox` 不支持 `-q:v`/QScale，返回 `videotoolbox_quality_mode_unavailable`，不会静默切换码控模式 |
| macOS Apple Silicon：CPU VMAF 与软件解码回退 | **not_run** | 同上；VideoToolbox 解码尝试失败时回退软件解码并在结果中记录解码方式 |
| macOS Apple Silicon：CUDA 不可用 | 代码路径断言已实现（非实机） | `tests/hardware/test_videotoolbox.py` 包含 `diag.evaluators["cuda"].available == False` 与 `status == ok` 断言，待 Mac 实机执行 |

## 已执行的测试命令与汇总

```bash
python -m ruff check src tests          # All checks passed
python -m mypy                          # Success: no issues found in 51 source files
python -m pytest                        # 单元 + 集成 + 硬件入口
```

- 单元测试：全部通过（覆盖模型/配置/路径、进程管理、FFmpeg 解析、输出校验与流策略、抽样统计、VMAF 统计与校验、搜索、缓存、任务状态、存储/锁、CLI、报告、固定素材清单）。
- 集成测试（真实 FFmpeg/FFprobe，本机 RTX 4070 SUPER）：进程层（非零退出、超时、取消）、探测、真实 NVENC 编码（含流保留/原子输出/不覆盖保护/dry-run、旋转元数据输入全流程自动旋转）、CPU VMAF、独立验证与扩大抽样、阶段中断恢复（探测/抽样/搜索/编码/验证、覆盖提交备份恢复、未预期异常落 FAILED 与报告）、任务锁并发拒绝、批处理失败隔离与输出目录排除、固定素材属性与不兼容输入拒绝，全部通过。
- 硬件测试：Windows NVIDIA 用例通过（HEVC/AV1 NVENC smoke、真实输出、GPU 设备锁）；CUDA VMAF 与 VideoToolbox 用例因本机能力/平台缺失按规则 `skip`（记录为 `not_run`）。
- 示例输出见 [docs/examples/](examples/README.md)。

## 在真实硬件上复验

```bash
# Windows + NVIDIA
python -m pytest tests/hardware/test_nvenc.py -v
# 如 FFmpeg 构建包含 libvmaf_cuda：
python -m pytest tests/hardware/test_cuda_vmaf.py -v

# macOS Apple Silicon
python -m pytest tests/hardware/test_videotoolbox.py -v

# 生成完整环境诊断 JSON
avenc doctor --json
```

## 仍需在真实硬件上确认的事项

1. macOS Apple Silicon（ARM64）实机上的 HEVC VideoToolbox 编码、QScale 行为、`hvc1` tag、CPU VMAF 与硬件/软件解码路径。
2. 含 `libvmaf_cuda` 的 FFmpeg 构建上的 CUDA VMAF 真实端到端运行（当前仅代码与测试入口，状态 `not_run`）。
3. 仅支持 HEVC NVENC 的较旧 NVIDIA GPU 上 AV1 NVENC 不可用时的实际展示与拒绝行为。
4. 长时长、大分辨率真实影片的吞吐与磁盘占用（功能正确性已通过短素材与长 64s 脱离测试验证，但未做性能基准承诺）。
