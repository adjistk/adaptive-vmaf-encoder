"""输入目录扫描（确定性排序、排除工作目录与已有输出）。"""

from __future__ import annotations

from pathlib import Path

from avenc.errors import InputError

MEDIA_EXTENSIONS = frozenset(
    {
        ".mkv",
        ".mp4",
        ".mov",
        ".m4v",
        ".avi",
        ".ts",
        ".m2ts",
        ".webm",
        ".flv",
        ".wmv",
        ".mpg",
        ".mpeg",
        ".3gp",
        ".ogv",
    }
)


def is_media_file(path: Path) -> bool:
    name = path.name.lower()
    if ".avenc." in name or ".partial." in name or ".backup." in name or ".failed." in name:
        return False
    return path.suffix.lower() in MEDIA_EXTENSIONS


def scan_inputs(
    root: Path,
    *,
    recursive: bool = True,
    exclude_dirs: list[Path] | None = None,
) -> list[Path]:
    """扫描目录下的媒体文件，按路径字符串不区分大小写排序，保证确定性。"""
    if not root.exists():
        raise InputError("input_missing", f"输入目录不存在：{root}", details={"path": str(root)})
    if not root.is_dir():
        raise InputError("input_invalid", f"输入路径不是目录：{root}", details={"path": str(root)})
    excluded: set[str] = set()
    for candidate in exclude_dirs or []:
        try:
            excluded.add(str(candidate.resolve()).lower())
        except OSError:
            excluded.add(str(candidate).lower())
    # 只跳过明确的缓存/隐藏目录；路径型排除（数据目录、输出目录）由 exclude_dirs 处理，
    # 不能按通用名称跳过用户素材目录（例如用户自己的 temp/reports/state/logs 子目录）。
    excluded_names = {"__pycache__"}
    results: list[Path] = []
    iterator = root.rglob("*") if recursive else root.glob("*")
    for path in iterator:
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        # 跳过隐藏/工作目录
        try:
            rel_parts = path.relative_to(root).parts[:-1]
        except ValueError:
            rel_parts = ()
        if any(part in excluded_names or part.startswith(".") for part in rel_parts):
            continue
        resolved = str(path.resolve()).lower()
        if any(resolved.startswith(ex + "/") or resolved.startswith(ex + "\\") for ex in excluded):
            continue
        if is_media_file(path):
            results.append(path)
    results.sort(key=lambda p: str(p.resolve()).lower())
    return results
