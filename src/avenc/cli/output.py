"""CLI 输出工具：严格区分 stdout（结果 / JSON）与 stderr（进度 / 诊断）。"""

from __future__ import annotations

import json
import sys
from typing import Any

from rich.console import Console

from avenc.errors import AvencError


class Output:
    """统一输出器。``--json`` 模式下 stdout 只输出机器可读 JSON。"""

    def __init__(self, json_mode: bool = False) -> None:
        self.json_mode = json_mode
        self.err_console = Console(stderr=True, highlight=False)
        self.out_console = Console(highlight=False)

    # ---- stdout ----
    def print_json(self, data: Any) -> None:
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n")
        sys.stdout.flush()

    def result(self, data: Any, render: Any | None = None) -> None:
        """输出命令最终结果：JSON 模式写 JSON，否则调用 render 或打印文本。"""
        if self.json_mode:
            self.print_json(data)
        elif render is not None:
            render(data)
        else:
            sys.stdout.write(str(data) + "\n")

    # ---- stderr ----
    def info(self, message: str) -> None:
        self.err_console.print(message, markup=False)

    def warning(self, message: str) -> None:
        self.err_console.print(f"[yellow]警告：[/yellow]{message}")

    def error(self, message: str) -> None:
        self.err_console.print(f"[red]错误：[/red]{message}")

    def hint(self, message: str) -> None:
        self.err_console.print(f"[dim]建议：{message}[/dim]")

    def progress(self, message: str) -> None:
        if not self.json_mode:
            self.err_console.print(f"[dim]{message}[/dim]")

    def emit_error(self, exc: AvencError) -> None:
        if self.json_mode:
            self.print_json({"ok": False, "error": exc.to_dict()})
        else:
            self.error(f"[{exc.code}] {exc.message}")
            self.hint(exc.hint)
            details = exc.details or {}
            if details.get("stderr_tail"):
                self.err_console.print(str(details["stderr_tail"])[-2000:], markup=False, highlight=False)
