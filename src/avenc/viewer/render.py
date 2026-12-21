"""把分析模型渲染为单文件 HTML（模板 + 内联 CSS/JS/数据）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = PACKAGE_DIR / "templates" / "report.html"
CSS_PATH = PACKAGE_DIR / "static" / "app.css"
JS_PATH = PACKAGE_DIR / "static" / "app.js"

TITLE_TOKEN = "/*__TITLE__*/"
CSS_TOKEN = "/*__CSS__*/"
DATA_TOKEN = "/*__DATA__*/"
JS_TOKEN = "/*__JS__*/"


def _inline_json(model: dict[str, Any]) -> str:
    """序列化内联数据并转义，避免内容提前闭合 <script> 标签。"""
    text = json.dumps(model, ensure_ascii=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_report_html(model: dict[str, Any]) -> str:
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    css = CSS_PATH.read_text(encoding="utf-8")
    js = JS_PATH.read_text(encoding="utf-8")
    title = f"avenc 任务分析报告（{model.get('summary', {}).get('total', 0)} 个任务）"
    html = template.replace(TITLE_TOKEN, title)
    html = html.replace(CSS_TOKEN, css)
    html = html.replace(DATA_TOKEN, _inline_json(model))
    html = html.replace(JS_TOKEN, js)
    return html


def write_report_html(model: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_report_html(model), encoding="utf-8")
    return output_path
