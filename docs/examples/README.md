# 端到端示例输出

本目录中的文件来自一次**真实运行**（Windows + NVIDIA RTX 4070 SUPER，FFmpeg 8.1.2 full build，显式 `--vmaf-backend cpu`），输入为固定测试素材 [tests/assets/media/sdr_h264_avc.mkv](../../tests/assets/media/sdr_h264_avc.mkv)（5 秒 H.264 SDR）：

```bash
avenc --data-dir <EXAMPLE_DATA> doctor --json
avenc --data-dir <EXAMPLE_DATA> encode tests/assets/media/sdr_h264_avc.mkv \
  --output-dir <EXAMPLE_OUTPUT> --encoder hevc_nvenc --vmaf-backend cpu --json
```

为保护隐私，输出中的本机用户目录、临时数据目录和工作区绝对路径已替换为 `<USER_HOME>`、`<EXAMPLE_DATA>`、`<EXAMPLE_OUTPUT>`、`<WORKSPACE>` 等占位符；其余字段与数值均为原始结果。

| 文件 | 说明 |
|---|---|
| `doctor_windows_rtx4070super.json` | `avenc doctor --json` 完整输出（该次运行使用 gyan.dev full build，不含 `libvmaf_cuda`，CUDA 后端明确不可用，退出码 10=部分支持） |
| `e2e_encode_result_short_video.json` | `avenc encode ... --json` 完整结果（含搜索候选、报告路径、任务摘要） |
| `task_report_short_video.json` | `reports/tasks/<task_id>.json` 单任务结构化报告 |
| `summary_sample.csv` | `reports/summary.csv` 汇总表 |
| `anomalies_sample.csv` | `reports/anomalies.csv` 异常表（此短片段无异常，仅含表头） |
| `events_sample.jsonl` | `state/events/<date>.jsonl` 结构化事件日志示例 |

> 说明：5 秒视频短于默认 5 秒抽样窗口，无法生成与搜索样本完全不重叠的独立验证样本，因此本次任务状态为 `completed_with_warnings`（`quality_warning=true`，报告含验证跳过说明），这是设计上的安全失败/警告路径，不是错误。正常 `completed` 路径与异常扩大抽样 `completed_with_warnings` 路径的真实端到端结果由 `tests/integration/test_verification.py` 在 32 秒 / 64 秒视频上验证。
