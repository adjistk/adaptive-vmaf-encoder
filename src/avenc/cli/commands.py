"""avenc CLI 命令实现。"""

from __future__ import annotations

import json
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from avenc import __version__
from avenc.acceleration.capability_detector import Diagnostics, run_capability_detection
from avenc.cli.output import Output
from avenc.core.batch_manager import BatchManager
from avenc.core.orchestrator import (
    EncodeOptions,
    ProgressInfo,
    TaskOrchestrator,
    exit_code_for_task,
)
from avenc.core.probe import collect_input_warnings, probe_media
from avenc.core.reports import build_anomaly_rows, build_summary_row, write_anomalies_export
from avenc.core.sampler import (
    plan_expanded_samples,
    plan_search_samples,
    plan_verification_samples,
)
from avenc.errors import AvencError, InputError
from avenc.models.encode_config import AppConfig, load_config
from avenc.models.task import TaskRecord, TaskStatus
from avenc.paths import AppPaths
from avenc.services.ffprobe import FFprobeService
from avenc.services.fingerprint import sha256_file
from avenc.services.process_runner import ProcessRunner
from avenc.viewer.analyze import build_model, load_tasks
from avenc.viewer.render import write_report_html

SUCCESS_STATUSES = (TaskStatus.COMPLETED, TaskStatus.COMPLETED_WITH_WARNINGS)


@dataclass
class AppState:
    config_path: Path | None
    data_dir: Path | None
    verbose: bool = False

    def load(self) -> tuple[AppConfig, AppPaths]:
        paths = AppPaths.default(data_dir=self.data_dir)
        config = load_config(self.config_path, paths)
        try:
            paths.ensure()
        except OSError as exc:
            raise AvencError(
                "state_write_failed",
                f"无法创建运行时数据目录 {paths.data_dir}：{exc}",
                hint="请使用 --data-dir 指定可写目录，或检查目录权限。",
            ) from exc
        return config, paths


def _state(ctx: typer.Context) -> AppState:
    state = ctx.obj
    if isinstance(state, AppState):
        return state
    return AppState(config_path=None, data_dir=None)


def _progress_handler(out: Output):  # type: ignore[no-untyped-def]
    def callback(info: ProgressInfo) -> None:
        if info.stage == "warning":
            out.warning(info.speed)
        elif info.stage == "encoding" and info.percent is not None:
            out.progress(f"编码中… {info.percent:5.1f}%  speed={info.speed or '?'}")

    return callback


def _task_summary(record: TaskRecord) -> dict[str, Any]:
    return build_summary_row(record).model_dump(mode="json")


def _record_payload(record: TaskRecord) -> dict[str, Any]:
    return {
        "ok": record.status in SUCCESS_STATUSES,
        "exit_code": exit_code_for_task(record),
        "task_id": record.task_id,
        "status": record.status.value,
        "task": _task_summary(record),
        "report_path": record.report_path,
        "anomaly_report_path": record.anomaly_report_path,
        "warnings": record.warnings,
        "error": record.error.model_dump(mode="json") if record.error else None,
        "record": record.model_dump(mode="json"),
    }


def _render_task_result(record: TaskRecord, payload: dict[str, Any]) -> None:
    console = Output().out_console
    summary = payload["task"]
    console.rule("任务结果")
    console.print(f"task_id：{record.task_id}")
    console.print(f"状态：{record.status.value}")
    console.print(f"输入：{record.input_path}")
    console.print(f"输出：{record.output_path or '（无）'}")
    console.print(f"编码器：{record.encoder} {record.encoder_quality_param}={record.selected_quality}")
    console.print(f"VMAF 后端：{record.vmaf_backend or '-'}")
    if summary.get("search_mean_vmaf") is not None:
        console.print(
            f"搜索候选质量：Mean={summary.get('search_mean_vmaf'):.3f} "
            f"P5={summary.get('search_p5_vmaf'):.3f} 样本字节={summary.get('search_sample_bytes')}"
        )
    if summary.get("verification_mean_vmaf") is not None:
        console.print(
            f"独立验证：Mean={summary.get('verification_mean_vmaf'):.3f} "
            f"P5={summary.get('verification_p5_vmaf'):.3f} P1={summary.get('verification_p1_vmaf'):.3f}"
        )
    if summary.get("expanded_mean_vmaf") is not None:
        console.print(
            f"扩大抽样：Mean={summary.get('expanded_mean_vmaf'):.3f} "
            f"P5={summary.get('expanded_p5_vmaf'):.3f}"
        )
    console.print(f"质量约束满足：{summary.get('quality_satisfied')} | 异常数：{summary.get('anomaly_count')}")
    if record.report_path:
        console.print(f"任务报告：{record.report_path}")
    if record.anomaly_report_path:
        console.print(f"异常报告：{record.anomaly_report_path}")
    for warning in record.warnings:
        console.print(f"[yellow]警告：[/yellow]{warning}")
    if record.error:
        console.print(f"[red]错误 [{record.error.code}]：[/red]{record.error.message}")
        console.print(f"[dim]建议：{record.error.hint}[/dim]")


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------
def _render_doctor(diag: Diagnostics) -> None:
    console = Output().out_console
    env = diag.environment
    console.rule("Adaptive VMAF Encoder — 环境诊断")
    console.print(f"avenc {diag.avenc_version} | Python {env.python_version} | OS {env.os_name} ({env.machine})")
    console.print(f"平台判定：{env.platform_type}（受支持：{'是' if env.supported_platform else '否'}）")
    console.print(f"FFmpeg：{env.ffmpeg_executable or '未找到'} | 版本 {env.ffmpeg_version or '不可用'}")
    if env.ffmpeg_error:
        console.print(f"  FFmpeg 错误：{env.ffmpeg_error}")
    console.print(f"FFprobe：{env.ffprobe_executable or '未找到'} | 可用：{'是' if env.ffprobe_available else '否'}")
    if env.ffprobe_error:
        console.print(f"  FFprobe 错误：{env.ffprobe_error}")
    if env.primary_gpu:
        gpu = env.primary_gpu
        console.print(f"GPU：{gpu.name} | 驱动 {gpu.driver_version or '未知'} | 显存 {gpu.memory_total_mb or '?'} MB")
    else:
        console.print(f"GPU：未检测到 NVIDIA GPU（{env.nvidia_error or '无'}）")

    enc_table = Table(title="编码器能力（含真实短片段 smoke test）", show_lines=True)
    enc_table.add_column("编码器")
    enc_table.add_column("可用")
    enc_table.add_column("错误码")
    enc_table.add_column("说明")
    for name, enc_caps in diag.encoders.items():
        enc_table.add_row(
            name,
            "✅" if enc_caps.available else "❌",
            enc_caps.code or "-",
            enc_caps.reason or "smoke test 通过",
        )
    console.print(enc_table)

    eval_table = Table(title="VMAF 后端能力", show_lines=True)
    eval_table.add_column("后端")
    eval_table.add_column("滤镜")
    eval_table.add_column("可用")
    eval_table.add_column("错误码")
    eval_table.add_column("说明")
    for backend, eval_caps in diag.evaluators.items():
        detail = eval_caps.reason or (eval_caps.smoke_test.message if eval_caps.smoke_test else "可用")
        eval_table.add_row(
            backend,
            eval_caps.filter_name,
            "✅" if eval_caps.available else "❌",
            eval_caps.code or "-",
            detail,
        )
    console.print(eval_table)

    if diag.cuda is not None:
        c = diag.cuda
        console.print(
            "CUDA："
            f"GPU={'是' if c.nvidia_gpu_detected else '否'}，"
            f"hwaccel cuda={'是' if c.cuda_hwaccel else '否'}，"
            f"NVDEC={'是' if c.nvdec_available else '否'}，"
            f"scale_cuda={'是' if c.scale_cuda_available else '否'}，"
            f"scale_npp={'是' if c.scale_npp_available else '否'}，"
            f"libvmaf_cuda={'是' if c.libvmaf_cuda_available else '否'}"
        )
    if diag.videotoolbox is not None:
        v = diag.videotoolbox
        console.print(
            "VideoToolbox："
            f"Apple Silicon={'是' if v.is_apple_silicon else '否'}，"
            f"hevc_videotoolbox={'是' if v.encoder_present else '否'}，"
            f"QScale={'是' if v.qscale_option_detected else '否'}，"
            f"CPU libvmaf={'是' if v.libvmaf_cpu_available else '否'}"
        )
    if diag.issues:
        console.print("[bold]问题：[/bold]")
        for item in diag.issues:
            console.print(f"  - {item}")
    if diag.warnings:
        console.print("[bold]警告：[/bold]")
        for item in diag.warnings:
            console.print(f"  - {item}")
    console.print(f"\n总体状态：{diag.status}（exit_code={diag.exit_code}）")


def doctor_command(ctx: typer.Context, json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON")) -> None:
    """检查环境、FFmpeg 能力、硬件编码器与 VMAF 后端。"""
    out = Output(json_output)
    try:
        state = _state(ctx)
        config, _paths = state.load()
        diag = run_capability_detection(config)
        payload: dict[str, Any] = {"ok": diag.exit_code == 0, **diag.to_json_dict()}
        out.result(payload, lambda data: _render_doctor(diag))
        raise typer.Exit(code=diag.exit_code)
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


def version_command(json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON")) -> None:
    out = Output(json_output)
    out.result({"name": "avenc", "version": __version__}, lambda data: print(f"avenc {data['version']}"))


# ---------------------------------------------------------------------------
# inspect
# ---------------------------------------------------------------------------
def _parse_time_value(value: str) -> float:
    text = value.strip()
    try:
        if ":" in text:
            parts = text.split(":")
            if len(parts) not in (2, 3):
                raise ValueError
            numbers = [float(p) for p in parts]
            if any(n < 0 for n in numbers):
                raise ValueError
            if len(numbers) == 2:
                total = numbers[0] * 60.0 + numbers[1]
            else:
                total = numbers[0] * 3600.0 + numbers[1] * 60.0 + numbers[2]
        else:
            total = float(text)
    except ValueError as exc:
        raise AvencError(
            "invalid_argument", f"无法解析时间值：{value}（支持秒或 HH:MM:SS(.mmm)）"
        ) from exc
    if total < 0:
        raise AvencError("invalid_argument", f"时间值不能为负：{value}")
    return total


def inspect_command(
    ctx: typer.Context,
    input_path: Path = typer.Argument(..., metavar="INPUT", help="要探测的媒体文件"),
    expanded: bool = typer.Option(
        False, "--expanded", help="只读预览搜索/独立验证/扩大抽样计划与覆盖范围（不编码、不计算 VMAF）"
    ),
    start: str | None = typer.Option(
        None, "--start", help="检查时间范围起点，支持秒或 HH:MM:SS(.mmm)；需与 --duration 搭配"
    ),
    duration: float | None = typer.Option(
        None, "--duration", help="时间范围长度（秒）；单独指定时从 0 开始，默认 10 秒"
    ),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """只读探测媒体信息、抽样计划预览或指定时间范围（不做编码、不计算全片 VMAF）。"""
    out = Output(json_output)
    try:
        runner = ProcessRunner()
        ffprobe = FFprobeService(runner)
        info = probe_media(ffprobe, input_path)
        warnings = collect_input_warnings(info)
        payload: dict[str, Any] = {
            "ok": True,
            "media": info.model_dump(mode="json"),
            "warnings": warnings,
        }
        if expanded:
            state = _state(ctx)
            paths = AppPaths.default(data_dir=state.data_dir)
            config = load_config(state.config_path, paths)
            digest = sha256_file(input_path)
            search_plan = plan_search_samples(info.duration, digest, config)
            verification_plan = plan_verification_samples(info.duration, digest, config, search_plan)
            expanded_plan = plan_expanded_samples(info.duration, digest, config, [])
            payload["sampling_preview"] = {
                "source_fingerprint": digest,
                "search": search_plan.model_dump(mode="json"),
                "verification": verification_plan.model_dump(mode="json"),
                "expanded": expanded_plan.model_dump(mode="json"),
                "notes": [
                    "本预览不编码、不计算 VMAF、不修改任何任务状态。",
                    "expanded 预览按无异常输入均匀抽取；实际运行仅在独立验证触发异常时执行。",
                ],
            }
        range_payload: dict[str, Any] | None = None
        if start is not None or duration is not None:
            start_seconds = _parse_time_value(start) if start is not None else 0.0
            range_duration = 10.0 if duration is None else float(duration)
            if range_duration <= 0:
                raise AvencError("invalid_argument", f"--duration 必须大于 0：{range_duration}")
            if start_seconds >= info.duration:
                raise InputError(
                    "input_invalid",
                    f"起始时间 {start_seconds:.3f}s 超出媒体时长 {info.duration:.3f}s",
                    details={"start": start_seconds, "media_duration": info.duration},
                )
            effective_duration = min(range_duration, max(0.0, info.duration - start_seconds))
            primary = info.primary_video
            if primary is None:
                raise InputError("no_video_stream", "输入文件不包含主视频流")
            stats = ffprobe.probe_range(
                input_path, start_seconds, effective_duration, stream_index=primary.index
            )
            stats["requested_duration_seconds"] = round(range_duration, 6)
            stats["truncated_to_media_end"] = effective_duration < range_duration - 1e-6
            stats["note"] = (
                "区间统计来自 FFprobe 视频包读取，仅用于定位检查；不等同于解码帧数或 VMAF 分数。"
            )
            range_payload = stats
            payload["range"] = stats
        if json_output:
            out.print_json(payload)
        else:
            console = out.out_console
            console.rule(f"媒体信息 — {input_path.name}")
            primary = info.primary_video
            console.print(f"路径：{info.path}")
            console.print(f"容器：{info.format_name} | 时长：{info.duration:.3f}s | 大小：{info.size} bytes")
            console.print(
                f"流数量：{info.stream_counts()} | 章节：{len(info.chapters)} | HDR：{info.is_hdr} | DV：{info.has_dolby_vision}"
            )
            if primary:
                console.print(
                    f"主视频：# {primary.index} {primary.codec_name} {primary.width}x{primary.height} "
                    f"{primary.pix_fmt} {primary.bit_depth}bit {primary.fps:.3f}fps "
                    f"VFR={primary.variable_frame_rate}"
                )
                console.print(f"色彩元数据：{primary.color_summary()}")
            for audio in info.audio_streams:
                console.print(
                    f"音频：# {audio.index} {audio.codec_name} {audio.channels}ch {audio.sample_rate}Hz lang={audio.language}"
                )
            for sub in info.subtitle_streams:
                console.print(f"字幕：# {sub.index} {sub.codec_name} lang={sub.language}")
            for other in info.other_streams:
                console.print(f"其他流：# {other.index} {other.codec_type} {other.codec_name} attached_pic={other.attached_pic}")
            if expanded:
                preview = payload["sampling_preview"]
                console.rule("抽样计划预览（只读）")
                console.print(f"源指纹：{preview['source_fingerprint']}")
                for kind in ("search", "verification", "expanded"):
                    plan = preview[kind]
                    segs = plan["segments"]
                    sampled = sum(float(s["duration"]) for s in segs)
                    pct = (sampled / info.duration * 100.0) if info.duration > 0 else 0.0
                    console.print(
                        f"{kind}: {len(segs)} 段 / {sampled:.1f}s ({pct:.2f}%) "
                        f"n_subsample={plan['n_subsample']} fingerprint={plan['plan_fingerprint'][:12]}"
                    )
                    if kind in ("search", "verification"):
                        for seg in segs:
                            console.print(
                                f"  - #{seg['index']} start={seg['start']:.3f}s duration={seg['duration']:.3f}s"
                            )
                for note in preview["notes"]:
                    console.print(f"[dim]{note}[/dim]")
            if range_payload is not None:
                console.rule("时间范围检查（只读）")
                console.print(
                    f"区间：{range_payload['start_seconds']:.3f}s + {range_payload['duration_seconds']:.3f}s "
                    f"（结束 {range_payload['end_seconds']:.3f}s）"
                )
                console.print(
                    f"视频包：{range_payload['video_packets']} | 字节：{range_payload['video_bytes']} | "
                    f"关键帧：{range_payload['keyframe_count']} | 平均码率：{range_payload['avg_bitrate_kbps']:.1f} kbps"
                )
                if range_payload["truncated_to_media_end"]:
                    console.print("[yellow]提示：[/yellow]请求时长超出媒体结尾，已截断到结尾。")
                console.print(f"[dim]{range_payload['note']}[/dim]")
            for warning in warnings:
                console.print(f"[yellow]提示：[/yellow]{warning}")
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


# ---------------------------------------------------------------------------
# encode
# ---------------------------------------------------------------------------
def _render_dry_run(payload: dict[str, Any]) -> None:
    console = Output().out_console
    console.rule("Dry-run（未修改任务状态）")
    console.print(f"输入：{payload['input']['path']}")
    console.print(f"输入指纹：{payload['input']['sha256']}")
    console.print(f"输出：{payload['output_path']}")
    console.print(f"编码器：{payload['encoder']} | VMAF 后端：{payload['vmaf_backend']} | 像素格式：{payload['pixel_format']}")
    console.print(f"容器：{payload['container']['extension']}（muxer={payload['container']['muxer']}）")
    console.print(f"配置哈希：{payload['config_hash']}")
    console.print(f"数据目录：{payload['working_dirs']['data_dir']}")
    console.print(f"样本缓存目录：{payload['working_dirs']['sample_cache_dir']}")
    plan = payload["sampling_plan"]
    console.print(f"搜索抽样：{len(plan['segments'])} 段，n_subsample={plan['n_subsample']}")
    for seg in plan["segments"]:
        console.print(f"  - start={seg['start']:.3f}s duration={seg['duration']:.3f}s")
    bounds = payload["search_bounds"]
    console.print(
        f"搜索边界：{bounds['param_name']} ∈ [{bounds['min_value']}, {bounds['max_value']}] "
        f"initial={bounds['initial_value']} max_attempts={bounds['max_attempts']}"
    )
    console.print("命令模板（初始参数）：")
    for key in ("sample_encode", "vmaf", "full_encode"):
        console.print(f"  [{key}] " + " ".join(payload["commands"][key]))
    for warning in payload.get("warnings", []):
        console.print(f"[yellow]提示：[/yellow]{warning}")


def _apply_quality_overrides(
    config: AppConfig,
    *,
    target_vmaf: float | None,
    tolerance: float | None,
    p5_minimum: float | None,
) -> None:
    from pydantic import ValidationError

    from avenc.errors import ConfigError

    try:
        if target_vmaf is not None:
            config.quality.target_vmaf = target_vmaf
        if tolerance is not None:
            config.quality.tolerance = tolerance
        if p5_minimum is not None:
            config.quality.p5_minimum = p5_minimum
    except ValidationError as exc:
        raise ConfigError(f"质量参数覆盖值非法：{exc}") from exc


def encode_command(
    ctx: typer.Context,
    input_path: Path = typer.Argument(..., metavar="INPUT", help="输入视频文件"),
    output: Path | None = typer.Option(None, "--output", "-o", help="输出文件路径或目录"),
    output_dir: Path | None = typer.Option(None, "--output-dir", help="输出目录（默认在输入同目录生成 *.avenc.*）"),
    encoder: str | None = typer.Option(None, "--encoder", help="编码器：hevc_nvenc / av1_nvenc / hevc_videotoolbox"),
    vmaf_backend: str = typer.Option("auto", "--vmaf-backend", help="VMAF 后端：auto / cuda / cpu（不会静默回退）"),
    target_vmaf: float | None = typer.Option(None, "--target-vmaf", help="目标平均 VMAF（覆盖配置 quality.target_vmaf）"),
    tolerance: float | None = typer.Option(None, "--tolerance", help="质量容差（覆盖配置 quality.tolerance）"),
    p5_minimum: float | None = typer.Option(None, "--p5-minimum", help="P5 最低分（覆盖配置 quality.p5_minimum）"),
    overwrite: bool = typer.Option(False, "--overwrite", help="允许覆盖已存在输出（先验证后原子替换并保留旧文件直到成功）"),
    allow_best_effort: bool = typer.Option(False, "--allow-best-effort", help="质量目标不可达时显式允许使用最佳候选继续（降级模式）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="展示解析后的配置/目录/能力/命令模板，不创建任务、不编码"),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """单文件自适应编码：质量约束搜索 → 正式编码 → 独立验证（默认不做全片 VMAF）。"""
    out = Output(json_output)
    try:
        state = _state(ctx)
        config, paths = state.load()
        _apply_quality_overrides(
            config, target_vmaf=target_vmaf, tolerance=tolerance, p5_minimum=p5_minimum
        )
        options = EncodeOptions(
            encoder=encoder,
            vmaf_backend=vmaf_backend,
            overwrite=True if overwrite else None,
            allow_best_effort=True if allow_best_effort else None,
            output=output,
            output_dir=output_dir,
        )
        orchestrator = TaskOrchestrator(config, paths, progress_callback=_progress_handler(out))
        if dry_run:
            payload = orchestrator.dry_run(input_path, options)
            out.result(payload, _render_dry_run)
            raise typer.Exit(code=0)
        if not json_output:
            out.progress(f"开始处理 {input_path}（编码器={encoder or '默认'}，VMAF 后端={vmaf_backend}）")
        record = orchestrator.encode_file(input_path, options)
        payload = _record_payload(record)
        out.result(payload, lambda data: _render_task_result(record, data))
        raise typer.Exit(code=payload["exit_code"])
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


# ---------------------------------------------------------------------------
# batch
# ---------------------------------------------------------------------------
def _render_batch(records: list[TaskRecord], summary: dict[str, Any]) -> None:
    console = Output().out_console
    console.rule("批量处理汇总")
    table = Table(show_lines=False)
    table.add_column("任务")
    table.add_column("输入")
    table.add_column("状态")
    table.add_column("质量")
    table.add_column("验证 Mean/P5")
    table.add_column("输出")
    for rec in records:
        row = build_summary_row(rec)
        quality = f"{rec.encoder_quality_param}={rec.selected_quality}" if rec.selected_quality is not None else "-"
        ver = (
            f"{row.verification_mean_vmaf:.2f}/{row.verification_p5_vmaf:.2f}"
            if row.verification_mean_vmaf is not None
            else "-"
        )
        table.add_row(rec.task_id, Path(rec.input_path).name, rec.status.value, quality, ver, rec.output_path or "-")
    console.print(table)
    console.print(
        f"总数 {summary['total']} | 完成 {summary['completed']} | 带警告完成 {summary['completed_with_warnings']} | "
        f"失败 {summary['failed']} | 目标不可达 {summary['quality_target_unreachable']} | "
        f"搜索不稳定 {summary['search_unstable']} | 中断 {summary['interrupted']}"
    )
    console.print(f"batch 报告：{summary.get('batch_report_path')}")


def batch_command(
    ctx: typer.Context,
    directory: Path = typer.Argument(..., metavar="DIRECTORY", help="输入目录"),
    output_dir: Path | None = typer.Option(
        None, "--output-dir", "--output", "-o", help="输出目录（默认在各输入同目录生成 *.avenc.*）"
    ),
    workers: int | None = typer.Option(None, "--workers", help="并发 worker 数（默认 execution.default_workers）"),
    encoder: str | None = typer.Option(None, "--encoder", help="编码器"),
    vmaf_backend: str = typer.Option("auto", "--vmaf-backend", help="VMAF 后端：auto / cuda / cpu"),
    target_vmaf: float | None = typer.Option(None, "--target-vmaf", help="目标平均 VMAF（覆盖配置 quality.target_vmaf）"),
    tolerance: float | None = typer.Option(None, "--tolerance", help="质量容差（覆盖配置 quality.tolerance）"),
    p5_minimum: float | None = typer.Option(None, "--p5-minimum", help="P5 最低分（覆盖配置 quality.p5_minimum）"),
    overwrite: bool = typer.Option(False, "--overwrite", help="允许覆盖已存在输出"),
    allow_best_effort: bool = typer.Option(False, "--allow-best-effort", help="显式允许不可达时降级"),
    recursive: bool = typer.Option(True, "--recursive/--no-recursive", help="是否递归扫描子目录"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅展示每个文件的解析结果，不创建任务、不编码"),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """批量目录处理：逐文件自适应编码、失败隔离、GPU 设备锁与汇总报告。"""
    out = Output(json_output)
    try:
        state = _state(ctx)
        config, paths = state.load()
        _apply_quality_overrides(
            config, target_vmaf=target_vmaf, tolerance=tolerance, p5_minimum=p5_minimum
        )
        options = EncodeOptions(
            encoder=encoder,
            vmaf_backend=vmaf_backend,
            overwrite=True if overwrite else None,
            allow_best_effort=True if allow_best_effort else None,
            output_dir=output_dir,
        )
        orchestrator = TaskOrchestrator(config, paths, progress_callback=_progress_handler(out))
        manager = BatchManager(orchestrator, workers=workers or config.execution.default_workers)
        if dry_run:
            items: list[dict[str, Any]] = []
            inputs = manager.scan(
                directory,
                recursive=recursive,
                exclude_dirs=[output_dir] if output_dir is not None else None,
            )
            for input_path in inputs:
                try:
                    items.append(orchestrator.dry_run(input_path, options))
                except AvencError as exc:
                    items.append({"ok": False, "input": {"path": str(input_path)}, "error": exc.to_dict()})
            payload = {
                "ok": True,
                "mode": "dry_run",
                "state_modified": False,
                "count": len(items),
                "items": items,
            }
            if json_output:
                out.print_json(payload)
            else:
                for item in items:
                    if item.get("ok"):
                        out.out_console.print(
                            f"[dry-run] {item['input']['path']} -> {item['output_path']} "
                            f"encoder={item['encoder']} vmaf={item['vmaf_backend']} "
                            f"segments={len(item['sampling_plan']['segments'])}"
                        )
                    else:
                        out.warning(f"{item['input']['path']}: [{item['error']['code']}] {item['error']['message']}")
                out.out_console.print(f"共 {len(items)} 个文件（dry-run，未修改任务状态）")
            raise typer.Exit(code=0)
        result = manager.run_directory(directory, options, recursive=recursive)
        payload = {
            "ok": result.exit_code == 0,
            "exit_code": result.exit_code,
            "summary": result.summary,
            "batch_report_path": result.batch_report_path,
            "tasks": [_record_payload(rec) for rec in result.records],
        }
        out.result(payload, lambda data: _render_batch(result.records, result.summary))
        raise typer.Exit(code=result.exit_code)
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------
def resume_command(
    ctx: typer.Context,
    task_id: str | None = typer.Argument(None, help="要恢复的 task_id；省略时恢复全部未完成任务"),
    all_tasks: bool = typer.Option(False, "--all", help="恢复全部未完成任务（与省略 task_id 等效）"),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """恢复被中断 / 取消 / 异常退出的任务（从已完成阶段继续，不重复已完成的评估）。"""
    out = Output(json_output)
    try:
        if all_tasks and task_id is not None:
            raise AvencError("invalid_argument", "不能同时指定 task_id 与 --all")
        if all_tasks:
            task_id = None
        state = _state(ctx)
        config, paths = state.load()
        orchestrator = TaskOrchestrator(config, paths, progress_callback=_progress_handler(out))
        if task_id is not None:
            record = orchestrator.resume_task(task_id)
            payload = _record_payload(record)
            out.result(payload, lambda data: _render_task_result(record, data))
            raise typer.Exit(code=payload["exit_code"])
        records = orchestrator.resume_incomplete_tasks()
        exit_code = 0
        for rec in records:
            if exit_code == 0:
                exit_code = exit_code_for_task(rec)
        payload = {
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "count": len(records),
            "tasks": [_record_payload(rec) for rec in records],
        }
        if json_output:
            out.print_json(payload)
        else:
            if not records:
                out.info("没有需要恢复的任务。")
            for rec in records:
                out.out_console.print(
                    f"{rec.task_id} -> {rec.status.value}（exit_code={exit_code_for_task(rec)}）"
                )
        raise typer.Exit(code=exit_code)
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


# ---------------------------------------------------------------------------
# history / task show / anomalies
# ---------------------------------------------------------------------------
def history_command(
    ctx: typer.Context,
    limit: int = typer.Option(20, "--limit", min=1, max=1000, help="最多返回的任务数"),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """列出历史任务与状态。"""
    out = Output(json_output)
    try:
        _config, paths = _state(ctx).load()
        orchestrator = TaskOrchestrator(_config, paths)
        records = orchestrator.list_tasks()[:limit]
        payload = {
            "ok": True,
            "count": len(records),
            "tasks": [_task_summary(rec) for rec in records],
        }
        if json_output:
            out.print_json(payload)
        else:
            console = out.out_console
            table = Table(title="历史任务")
            table.add_column("task_id")
            table.add_column("状态")
            table.add_column("编码器")
            table.add_column("质量参数")
            table.add_column("输入")
            table.add_column("输出")
            table.add_column("错误")
            for rec in records:
                row = build_summary_row(rec)
                quality = (
                    f"{rec.encoder_quality_param}={rec.selected_quality}"
                    if rec.selected_quality is not None
                    else "-"
                )
                table.add_row(
                    rec.task_id,
                    rec.status.value,
                    rec.encoder,
                    quality,
                    Path(rec.input_path).name,
                    Path(rec.output_path).name if rec.output_path else "-",
                    row.error_code or "-",
                )
            console.print(table)
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


task_app = typer.Typer(help="任务状态查询")


@task_app.command("show")
def task_show_command(
    ctx: typer.Context,
    task_id: str = typer.Argument(..., help="task_id"),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """查看单个任务的状态、阶段、搜索候选、验证结果与错误信息。"""
    out = Output(json_output)
    try:
        _config, paths = _state(ctx).load()
        orchestrator = TaskOrchestrator(_config, paths)
        record = orchestrator.get_task(task_id)
        payload = _record_payload(record)
        if json_output:
            out.print_json(payload)
        else:
            _render_task_result(record, payload)
            console = out.out_console
            console.print(f"已完成阶段：{record.completed_phases}")
            search = record.search_result or {}
            candidates = search.get("candidates") or []
            if candidates:
                table = Table(title="搜索候选")
                table.add_column("参数")
                table.add_column("Mean")
                table.add_column("P5")
                table.add_column("样本字节")
                table.add_column("通过")
                table.add_column("缓存")
                for cand in candidates:
                    vmaf = cand.get("vmaf", {})
                    table.add_row(
                        str(cand.get("quality_value")),
                        f"{vmaf.get('mean_vmaf', 0):.3f}",
                        f"{vmaf.get('p5_vmaf', 0):.3f}",
                        str(cand.get("sample_bytes")),
                        "是" if cand.get("passed") else "否",
                        "是" if cand.get("cached") else "否",
                    )
                console.print(table)
            if record.verification_result:
                ver = record.verification_result
                console.print(f"验证通过：{ver.get('passed')} | 触发原因：{ver.get('trigger_reasons')}")
            if record.expanded_result:
                exp = record.expanded_result
                console.print(f"扩大抽样通过：{exp.get('passed')} | 触发原因：{exp.get('trigger_reasons')}")
            if record.transitions:
                console.print("状态转换历史：")
                for tr in record.transitions[-12:]:
                    console.print(
                        f"  {tr.timestamp} {tr.from_status.value} -> {tr.to_status.value} ({tr.reason or tr.phase})"
                    )
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


def anomalies_command(
    ctx: typer.Context,
    task_id: str | None = typer.Argument(None, help="指定 task_id；省略则列出全部任务的异常报告"),
    export: Path | None = typer.Option(
        None, "--export", help="导出异常汇总 CSV 到指定路径（无异常时也写出表头）"
    ),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """查看抽样验证异常清单（来自 reports/anomalies/ 与任务状态），可导出 CSV。"""
    out = Output(json_output)
    try:
        _config, paths = _state(ctx).load()
        orchestrator = TaskOrchestrator(_config, paths)
        items: list[dict[str, Any]] = []
        export_rows = []
        if task_id is not None:
            record = orchestrator.get_task(task_id)
            export_rows = build_anomaly_rows(record)
            path = paths.anomaly_report_path(task_id)
            if path.exists():
                items.append(json.loads(path.read_text(encoding="utf-8")))
            else:
                items.append(
                    {
                        "task_id": task_id,
                        "anomalies": [row.model_dump(mode="json") for row in export_rows],
                    }
                )
        else:
            for record in orchestrator.list_tasks():
                export_rows.extend(build_anomaly_rows(record))
            for path in sorted(paths.anomalies_dir.glob("*.json")):
                try:
                    items.append(json.loads(path.read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
        payload: dict[str, Any] = {"ok": True, "count": len(items), "reports": items}
        if export is not None:
            written_path = write_anomalies_export(export, export_rows)
            payload["exported_path"] = str(written_path.resolve())
            payload["exported_count"] = len(export_rows)
        if json_output:
            out.print_json(payload)
        else:
            console = out.out_console
            if export is not None:
                console.print(
                    f"已导出 {payload['exported_count']} 条异常记录到 {payload['exported_path']}"
                )
            table = Table(title="异常清单（位置来自抽样，不代表全部失真帧）")
            table.add_column("task_id")
            table.add_column("阶段")
            table.add_column("区间")
            table.add_column("起点(s)")
            table.add_column("时长(s)")
            table.add_column("Mean")
            table.add_column("P5")
            table.add_column("原因")
            has_rows = False
            for report in items:
                for item in report.get("anomalies", []):
                    has_rows = True
                    table.add_row(
                        str(report.get("task_id", "")),
                        str(item.get("stage", "")),
                        str(item.get("segment_index", "")),
                        str(item.get("start_seconds", item.get("start", ""))),
                        str(item.get("duration_seconds", item.get("duration", ""))),
                        str(item.get("segment_mean_vmaf", item.get("mean_vmaf", ""))),
                        str(item.get("segment_p5_vmaf", item.get("p5_vmaf", ""))),
                        str(item.get("reason", "")),
                    )
            if has_rows:
                console.print(table)
            else:
                out.info("没有异常记录。")
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc


# ---------------------------------------------------------------------------
# report web
# ---------------------------------------------------------------------------
report_app = typer.Typer(help="报告与可视化")


@report_app.command("web")
def report_web_command(
    ctx: typer.Context,
    output: Path = typer.Option(
        Path("avenc-tasks.html"), "--output", "-o", help="输出 HTML 文件路径"
    ),
    task_ids: list[str] | None = typer.Option(
        None, "--task", help="只分析指定 task_id，可重复指定"
    ),
    no_open: bool = typer.Option(False, "--no-open", help="生成后不在浏览器中自动打开网页"),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读 JSON"),
) -> None:
    """生成可离线打开的任务分析可视化网页（单文件 HTML）。"""
    out = Output(json_output)
    try:
        _config, paths = _state(ctx).load()
        if task_ids:
            missing = [tid for tid in task_ids if not paths.task_path(tid).exists()]
            if missing:
                raise AvencError("task_not_found", f"任务不存在：{', '.join(missing)}")
        raw_tasks = load_tasks(paths.tasks_dir, task_ids)
        if not raw_tasks:
            raise AvencError("task_not_found", f"未找到可分析的任务 JSON：{paths.tasks_dir}")
        model = build_model(raw_tasks)
        written = write_report_html(model, output.expanduser().resolve())
        opened = False
        if not json_output and not no_open:
            try:
                opened = bool(webbrowser.open(written.as_uri()))
            except (OSError, webbrowser.Error):
                opened = False
        payload: dict[str, Any] = {
            "ok": True,
            "output_path": str(written),
            "task_count": len(raw_tasks),
            "summary": model["summary"],
            "opened": opened,
        }
        out.result(
            payload,
            lambda data: out.out_console.print(
                f"已生成任务分析网页：{data['output_path']}（共 {data['task_count']} 个任务）"
                + ("，已在浏览器中打开" if data.get("opened") else "")
            ),
        )
    except AvencError as exc:
        out.emit_error(exc)
        raise typer.Exit(code=exc.exit_code) from exc
