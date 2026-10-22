from __future__ import annotations

import shutil
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .constants import CATEGORIES
from .task import Task


class QueueStore:
    def __init__(self, queue_root: Path, mweb_root: Path, categories: list[str] | None = None):
        self.root = queue_root
        self.mweb_root = mweb_root
        self.pending = self.root / "pending"
        self.processing = self.root / "processing"
        self.done = self.root / "done"
        self.failed = self.root / "failed"
        self.retryable = self.root / "retryable"
        self.assets = self.root / "assets"
        self.categories = categories or CATEGORIES

    def init_dirs(self) -> None:
        for path in [
            self.pending,
            self.processing,
            self.done,
            self.failed,
            self.retryable,
            self.assets,
        ]:
            path.mkdir(parents=True, exist_ok=True)
        for category in self.categories:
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

    def mark_retryable(self, task: Task, error: str) -> Path:
        try:
            data = json.loads(task.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        retry_count = int(data.get("retry_count", 0)) + 1
        return self._finish(
            task,
            self.retryable,
            "retryable",
            error,
            retry_count=retry_count,
            next_retry_at=(
                datetime.now().astimezone()
                + timedelta(seconds=min(300, 15 * retry_count))
            ).isoformat(),
        )

    def requeue_retryable(self) -> int:
        now = datetime.now().astimezone()
        moved = 0
        for path in sorted(self.retryable.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_next = str(data.get("next_retry_at") or "")
            if raw_next:
                try:
                    if datetime.fromisoformat(raw_next) > now:
                        continue
                except ValueError:
                    pass
            data["status"] = "pending"
            _write_text_atomic(
                path,
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            )
            shutil.move(str(path), str(self.pending / path.name))
            moved += 1
        return moved

    def recover_legacy_model_failures(self) -> int:
        moved = 0
        markers = (
            "ollama request failed",
            "connection refused",
            "lm studio",
            "deepseek",
            "模型请求失败",
        )
        for path in sorted(self.failed.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            error = str(data.get("error") or "").lower()
            if not any(marker in error for marker in markers):
                continue
            data.update(
                {
                    "status": "retryable",
                    "next_retry_at": datetime.now().astimezone().isoformat(),
                }
            )
            target = self.retryable / path.name
            _write_text_atomic(
                target,
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            )
            path.unlink()
            moved += 1
        return moved

    def attachment_path(self, item: str) -> Path:
        path = Path(item).expanduser()
        if path.is_absolute():
            return path
        return self.root / path

    def _finish(
        self,
        task: Task,
        folder: Path,
        status: str,
        error: str = "",
        **updates,
    ) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        _write_text_atomic(
            task.path,
            task.to_json(status=status, error=error, **updates),
        )
        target = folder / task.path.name
        shutil.move(str(task.path), str(target))
        return target


def _write_text_atomic(path: Path, value: str) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(path)
