from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .constants import CATEGORIES, MODES
from .ollama import NoteDraft
from .task import Task

if TYPE_CHECKING:
    from .topics import GeneratedNote


@dataclass(frozen=True)
class WrittenNote:
    path: Path
    category: str
    title: str
    capture_ids: list[str] = field(default_factory=list)


class MWebWriter:
    def __init__(self, root: Path, categories: list[str] | None = None):
        self.root = root
        self.categories = categories or CATEGORIES

    def write(self, task: Task, draft: NoteDraft, source_url: str, assets: list[Path]) -> WrittenNote:
        category = draft.category if draft.category in self.categories else self._fallback_category()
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
            f"source: {escape_yaml(task.source or source_url)}",
            f"source_url: {escape_yaml(source_url)}",
            f"bundle_id: {escape_yaml(task.bundle_id)}",
            f"source_message_ids: [{escape_yaml(task.source_message_id) if task.source_message_id else ''}]",
            f"tags: [{', '.join(escape_yaml(tag) for tag in draft.tags)}]",
            "---",
            "",
            body,
        ]
        if images:
            text.extend(["", "## 图片", "", images])
        filename.write_text("\n".join(text).strip() + "\n", encoding="utf-8")
        return WrittenNote(
            path=filename,
            category=category,
            title=title,
            capture_ids=[task.id],
        )

    def write_generated(self, note: "GeneratedNote", tasks: dict[str, Task]) -> WrittenNote:
        category = note.draft.category if note.draft.category in self.categories else self._fallback_category()
        title = clean_title(note.draft.title)
        folder = self.root / category
        media = folder / "media" / note.id
        folder.mkdir(parents=True, exist_ok=True)
        media.mkdir(parents=True, exist_ok=True)

        copied = []
        for raw in note.assets:
            asset = Path(raw)
            if not asset.is_file():
                continue
            target = unique_path(media / safe_filename(asset.name))
            shutil.copy2(asset, target)
            copied.append(target)

        source_tasks = [tasks[item] for item in note.capture_ids if item in tasks]
        created_values = sorted(task.created_at for task in source_tasks if task.created_at)
        created = created_values[0] if created_values else datetime.now().astimezone().isoformat()
        source_types = {task.source_type for task in source_tasks}
        source_type = next(iter(source_types)) if len(source_types) == 1 else "mixed"
        sources = {task.source for task in source_tasks if task.source}
        source = (
            next(iter(sources))
            if len(sources) == 1
            else ("mixed" if sources else "")
        )
        bundle_ids = sorted({task.bundle_id for task in source_tasks if task.bundle_id})
        source_message_ids = [
            task.source_message_id
            for task in source_tasks
            if task.source_message_id
        ]
        filename = unique_path(folder / f"{safe_filename(title)}.md")
        text = [
            "---",
            f"title: {escape_yaml(title)}",
            f"created: {escape_yaml(created)}",
            f"mode: {note.mode}",
            f"mode_name: {MODES[note.mode]}",
            f"category: {escape_yaml(category)}",
            f"source_type: {source_type}",
            f"source: {escape_yaml(source)}",
            f"bundle_id: {escape_yaml(bundle_ids[0] if len(bundle_ids) == 1 else '')}",
            f"source_message_ids: [{', '.join(escape_yaml(item) for item in source_message_ids)}]",
            f"verification_needed: {'true' if note.verification_needed else 'false'}",
            f"capture_ids: [{', '.join(escape_yaml(item) for item in note.capture_ids)}]",
            f"tags: [{', '.join(escape_yaml(tag) for tag in note.draft.tags)}]",
            "---",
            "",
            note.draft.body.strip(),
        ]
        if note.sources:
            text.extend(["", "## 来源", "", *(f"- {url}" for url in note.sources)])
        if copied:
            text.extend(
                [
                    "",
                    "## 图片",
                    "",
                    *(f"![{item.name}]({item.relative_to(folder).as_posix()})" for item in copied),
                ]
            )
        filename.write_text("\n".join(text).strip() + "\n", encoding="utf-8")
        return WrittenNote(
            path=filename,
            category=category,
            title=title,
            capture_ids=list(note.capture_ids),
        )

    def _fallback_category(self) -> str:
        return "未分类" if "未分类" in self.categories else self.categories[0]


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
