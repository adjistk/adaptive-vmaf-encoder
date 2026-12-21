"""任务分析可视化网页的命令行入口。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from avenc.paths import AppPaths
from avenc.viewer.analyze import build_model, load_tasks
from avenc.viewer.render import write_report_html


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m avenc.viewer",
        description="读取 avenc 任务 JSON 并生成可离线打开的单文件分析网页。",
    )
    parser.add_argument("--data-dir", help="avenc 数据目录（默认使用 AppPaths.default()）")
    parser.add_argument("--tasks-dir", help="直接指定任务 JSON 目录（覆盖 --data-dir 推导）")
    parser.add_argument("--task", action="append", dest="task_ids", help="只分析指定 task_id，可重复")
    parser.add_argument("-o", "--output", default="avenc-tasks.html", help="输出 HTML 路径")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.tasks_dir:
        tasks_dir = Path(args.tasks_dir).expanduser()
    else:
        data_dir = Path(args.data_dir).expanduser() if args.data_dir else None
        tasks_dir = AppPaths.default(data_dir=data_dir).tasks_dir
    if not tasks_dir.is_dir():
        print(f"任务目录不存在：{tasks_dir}")
        return 1
    raw_tasks = load_tasks(tasks_dir, args.task_ids)
    if not raw_tasks:
        print(f"未在 {tasks_dir} 找到可分析的任务 JSON")
        return 1
    model = build_model(raw_tasks)
    output = write_report_html(model, Path(args.output).expanduser().resolve())
    summary = model["summary"]
    print(
        f"已生成 {output}（任务 {summary['total']} 个：completed={summary['completed']} "
        f"completed_with_warnings={summary['completed_with_warnings']} failed={summary['failed']}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
