from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ServerConfig:
    database_url: str
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_webhook_secret: str
    worker_token: str
    public_base_url: str
    download_secret: str
    storage_root: Path
    timezone: str
    raw_retention_days: int
    result_retention_days: int
    direct_file_max_mb: int

    @classmethod
    def from_env(cls) -> "ServerConfig":
        return cls(
            database_url=_required("DATABASE_URL"),
            telegram_bot_token=_required("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_required("TELEGRAM_CHAT_ID"),
            telegram_webhook_secret=_required("TELEGRAM_WEBHOOK_SECRET"),
            worker_token=_required("WORKER_TOKEN"),
            public_base_url=_required("PUBLIC_BASE_URL").rstrip("/"),
            download_secret=_required("DOWNLOAD_SECRET"),
            storage_root=Path(os.environ.get("STORAGE_ROOT", "/data")).resolve(),
            timezone=os.environ.get("TIMEZONE", "Asia/Shanghai"),
            raw_retention_days=int(os.environ.get("RAW_RETENTION_DAYS", "90")),
            result_retention_days=int(os.environ.get("RESULT_RETENTION_DAYS", "30")),
            direct_file_max_mb=int(os.environ.get("DIRECT_FILE_MAX_MB", "45")),
        )


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing environment variable: {name}")
    return value
