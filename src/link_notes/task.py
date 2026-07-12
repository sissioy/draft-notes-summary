from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import MODES, SOURCE_TYPES


@dataclass(frozen=True)
class Task:
    id: str
    created_at: str
    mode: str
    source_type: str
    url: str
    text: str
    attachments: list[str]
    status: str
    path: Path

    @classmethod
    def from_path(cls, path: Path) -> "Task":
        data = json.loads(path.read_text(encoding="utf-8"))
        task = cls(
            id=str(data["id"]),
            created_at=str(data.get("created_at", "")),
            mode=str(data["mode"]),
            source_type=str(data["source_type"]),
            url=str(data.get("url", "")),
            text=str(data.get("text", "")),
            attachments=[str(item) for item in data.get("attachments", [])],
            status=str(data.get("status", "pending")),
            path=path,
        )
        task.validate()
        return task

    def validate(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"invalid mode: {self.mode}")
        if self.source_type not in SOURCE_TYPES:
            raise ValueError(f"invalid source_type: {self.source_type}")
        if not self.id:
            raise ValueError("missing task id")
        if self.source_type in {"url", "mixed"} and not self.url and not self.text:
            raise ValueError("url task has no url or text")
        if self.source_type == "text" and not self.text:
            raise ValueError("text task has no text")
        if self.source_type == "image" and not self.attachments:
            raise ValueError("image task has no attachments")

    def to_json(self, **updates: Any) -> str:
        data = {
            "id": self.id,
            "created_at": self.created_at,
            "mode": self.mode,
            "source_type": self.source_type,
            "url": self.url,
            "text": self.text,
            "attachments": self.attachments,
            "status": self.status,
        }
        data.update(updates)
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
