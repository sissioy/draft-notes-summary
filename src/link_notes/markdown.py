from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .constants import CATEGORIES, MODES
from .ollama import NoteDraft
from .task import Task


@dataclass(frozen=True)
class WrittenNote:
    path: Path
    category: str
    title: str


class MWebWriter:
    def __init__(self, root: Path):
        self.root = root

    def write(self, task: Task, draft: NoteDraft, source_url: str, assets: list[Path]) -> WrittenNote:
        category = draft.category if draft.category in CATEGORIES else "未分类"
        title = clean_title(draft.title)
        folder = self.root / category
        media = folder / "media" / task.id
        folder.mkdir(parents=True, exist_ok=True)
        media.mkdir(parents=True, exist_ok=True)

        copied = []
        for asset in assets:
            if asset.exists():
                target = media / safe_filename(asset.name)
                shutil.copy2(asset, target)
                copied.append(target)

        filename = unique_path(folder / f"{safe_filename(title)}.md")
        created = task.created_at or datetime.now().astimezone().isoformat()
        body = draft.body.strip()
        image_lines = []
        for item in copied:
            rel = item.relative_to(folder)
            image_lines.append(f"![{item.name}]({rel.as_posix()})")
        images = "\n\n".join(image_lines)

        text = [
            "---",
            f"title: {escape_yaml(title)}",
            f"created: {escape_yaml(created)}",
            f"mode: {task.mode}",
            f"mode_name: {MODES[task.mode]}",
            f"category: {category}",
            f"source_type: {task.source_type}",
            f"source: {escape_yaml(source_url)}",
            f"tags: [{', '.join(escape_yaml(tag) for tag in draft.tags)}]",
            "---",
            "",
            body,
        ]
        if images:
            text.extend(["", "## 图片", "", images])
        filename.write_text("\n".join(text).strip() + "\n", encoding="utf-8")
        return WrittenNote(path=filename, category=category, title=title)


def clean_title(value: str) -> str:
    text = re.sub(r"\s+", " ", value).strip()
    return text[:80] or "未命名笔记"


def safe_filename(value: str) -> str:
    text = re.sub(r"[\\/:*?\"<>|#\n\r\t]", "_", value).strip(". ")
    text = re.sub(r"\s+", " ", text)
    return text[:80] or "untitled"


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    for i in range(2, 1000):
        candidate = path.with_name(f"{stem}-{i}{suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"cannot create unique filename for {path}")


def escape_yaml(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
