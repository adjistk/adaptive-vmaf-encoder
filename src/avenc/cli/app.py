"""avenc CLI 入口（Typer）。"""

from __future__ import annotations

from pathlib import Path

import typer

from avenc import __version__
from avenc.cli.commands import (
    AppState,
    anomalies_command,
    batch_command,
    doctor_command,
    encode_command,
    history_command,
    inspect_command,
    report_app,
    resume_command,
    task_app,
    version_command,
)
from avenc.errors import EXIT_FAILURE, EXIT_OK, AvencError

app = typer.Typer(
    name="avenc",
    help="Adaptive VMAF Encoder — Windows NVIDIA / macOS Apple Silicon 本地自适应硬件编码 CLI。",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"avenc {__version__}")
        raise typer.Exit(code=EXIT_OK)


@app.callback()
def root(
    ctx: typer.Context,
    config: Path | None = typer.Option(
        None, "--config", "-c", help="配置文件路径（默认：当前目录 config.yaml 或用户配置目录）", dir_okay=False
    ),
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="运行时数据目录（state/temp/reports/logs），默认使用 platformdirs 用户数据目录"
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="输出更详细的诊断信息"),
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="显示版本号并退出"
    ),
) -> None:
    ctx.obj = AppState(config_path=config, data_dir=data_dir, verbose=verbose)


app.command("doctor")(doctor_command)
app.command("version")(version_command)
app.command("inspect")(inspect_command)
app.command("encode")(encode_command)
app.command("batch")(batch_command)
app.command("resume")(resume_command)
app.command("history")(history_command)
app.command("anomalies")(anomalies_command)
app.add_typer(task_app, name="task")
app.add_typer(report_app, name="report")


def main(argv: list[str] | None = None) -> None:
    try:
        app(prog_name="avenc", args=argv, standalone_mode=True)
    except AvencError as exc:  # 兜底：命令内部未捕获的 AvencError
        typer.echo(f"[{exc.code}] {exc.message}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    except Exception as exc:  # noqa: BLE001 - 兜底未知异常，避免向用户泄露 traceback
        typer.echo(f"[internal_error] {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=EXIT_FAILURE) from exc


if __name__ == "__main__":
    main()
