from __future__ import annotations

import json
from dataclasses import dataclass, field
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
    source: str = ""
    source_fingerprint: str = ""
    verification_needed: bool = False
    mode_reason: str = ""
    urls: list[str] = field(default_factory=list)
    bundle_id: str = ""
    source_message_id: str = ""
    mode_selected_at: str = ""
    ingest_warnings: list[str] = field(default_factory=list)

    @classmethod
    def from_path(cls, path: Path) -> "Task":
        data = json.loads(path.read_text(encoding="utf-8"))
        urls = [str(item) for item in data.get("urls", []) if str(item)]
        url = str(data.get("url", ""))
        if not urls and url:
            urls = [url]
        if not url and urls:
            url = urls[0]
        task = cls(
            id=str(data["id"]),
            created_at=str(data.get("created_at", "")),
            mode=str(data["mode"]),
            source_type=str(data["source_type"]),
            url=url,
            text=str(data.get("text", "")),
            attachments=[str(item) for item in data.get("attachments", [])],
            status=str(data.get("status", "pending")),
            path=path,
            source=str(data.get("source", "")),
            source_fingerprint=str(data.get("source_fingerprint", "")),
            verification_needed=bool(data.get("verification_needed", False)),
            mode_reason=str(data.get("mode_reason", "")),
            urls=urls,
            bundle_id=str(data.get("bundle_id", "")),
            source_message_id=str(data.get("source_message_id", "")),
            mode_selected_at=str(data.get("mode_selected_at", "")),
            ingest_warnings=[
                str(item)
                for item in data.get("ingest_warnings", [])
                if str(item).strip()
            ],
        )
        task.validate()
        return task

    def validate(self) -> None:
        if self.mode not in {*MODES, "auto"}:
            raise ValueError(f"invalid mode: {self.mode}")
        if self.source_type not in SOURCE_TYPES:
            raise ValueError(f"invalid source_type: {self.source_type}")
        if not self.id:
            raise ValueError("missing task id")
        if self.source_type in {"url", "mixed"} and not self.url and not self.urls and not self.text:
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
            "source": self.source,
            "source_fingerprint": self.source_fingerprint,
            "verification_needed": self.verification_needed,
            "mode_reason": self.mode_reason,
            "urls": self.urls or ([self.url] if self.url else []),
            "bundle_id": self.bundle_id,
            "source_message_id": self.source_message_id,
            "mode_selected_at": self.mode_selected_at,
            "ingest_warnings": self.ingest_warnings,
        }
        data.update(updates)
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"
