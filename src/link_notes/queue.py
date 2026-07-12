from __future__ import annotations

import shutil
from pathlib import Path

from .constants import CATEGORIES
from .task import Task


class QueueStore:
    def __init__(self, queue_root: Path, mweb_root: Path):
        self.root = queue_root
        self.mweb_root = mweb_root
        self.pending = self.root / "pending"
        self.processing = self.root / "processing"
        self.done = self.root / "done"
        self.failed = self.root / "failed"
        self.assets = self.root / "assets"

    def init_dirs(self) -> None:
        for path in [self.pending, self.processing, self.done, self.failed, self.assets]:
            path.mkdir(parents=True, exist_ok=True)
        for category in CATEGORIES:
            (self.mweb_root / category).mkdir(parents=True, exist_ok=True)

    def pending_tasks(self) -> list[Path]:
        return sorted(self.pending.glob("*.json"))

    def claim(self, path: Path) -> Task:
        target = self.processing / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))
        return Task.from_path(target)

    def mark_done(self, task: Task) -> Path:
        return self._finish(task, self.done, "done")

    def mark_failed(self, task: Task, error: str) -> Path:
        return self._finish(task, self.failed, "failed", error)

    def attachment_path(self, item: str) -> Path:
        path = Path(item).expanduser()
        if path.is_absolute():
            return path
        return self.root / path

    def _finish(self, task: Task, folder: Path, status: str, error: str = "") -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        task.path.write_text(
            task.to_json(status=status, error=error),
            encoding="utf-8",
        )
        target = folder / task.path.name
        shutil.move(str(task.path), str(target))
        return target
