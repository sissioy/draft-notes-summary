from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from .config import RemoteConfig


class RemoteClient:
    def __init__(self, config: RemoteConfig):
        if not config.worker_token:
            raise RuntimeError("remote.worker_token is required")
        self.config = config
        self.headers = {"Authorization": f"Bearer {config.worker_token}"}

    def next_batch(self) -> dict[str, Any] | None:
        with httpx.Client(timeout=60) as client:
            response = client.get(
                f"{self.config.base_url}/api/v1/batches/next",
                params={"worker_id": self.config.worker_id},
                headers=self.headers,
            )
            response.raise_for_status()
            payload = response.json()
        return payload if payload.get("batch") else None

    def download_attachments(self, payload: dict[str, Any], root: Path) -> dict[str, list[Path]]:
        paths: dict[str, list[Path]] = {}
        with httpx.Client(timeout=300) as client:
            for capture in payload["captures"]:
                capture_id = str(capture["id"])
                for attachment in capture.get("attachments", []):
                    folder = root / "input" / capture_id
                    folder.mkdir(parents=True, exist_ok=True)
                    filename = safe_remote_filename(str(attachment.get("filename") or attachment["id"]))
                    path = folder / filename
                    url = str(attachment["download_url"])
                    if url.startswith("/"):
                        url = self.config.base_url + url
                    with client.stream("GET", url, headers=self.headers) as response:
                        response.raise_for_status()
                        with path.open("wb") as output:
                            for chunk in response.iter_bytes():
                                output.write(chunk)
                    paths.setdefault(capture_id, []).append(path)
        return paths

    def upload_result(self, batch_id: str, bundle: Path, manifest: dict[str, Any]) -> None:
        with bundle.open("rb") as source, httpx.Client(timeout=600) as client:
            response = client.post(
                f"{self.config.base_url}/api/v1/batches/{batch_id}/result",
                headers=self.headers,
                data={"manifest": json.dumps(manifest, ensure_ascii=False)},
                files={"bundle": (bundle.name, source, "application/zip")},
            )
            response.raise_for_status()

    def heartbeat(self, batch_id: str) -> None:
        with httpx.Client(timeout=60) as client:
            response = client.post(
                f"{self.config.base_url}/api/v1/batches/{batch_id}/heartbeat",
                headers=self.headers,
                json={"worker_id": self.config.worker_id},
            )
            response.raise_for_status()

    def report_failure(self, batch_id: str, stage: str, error: str, retryable: bool = True) -> None:
        with httpx.Client(timeout=60) as client:
            response = client.post(
                f"{self.config.base_url}/api/v1/batches/{batch_id}/failure",
                headers=self.headers,
                json={"stage": stage, "error": error, "retryable": retryable},
            )
            response.raise_for_status()


def safe_remote_filename(value: str) -> str:
    name = Path(value).name.replace("\x00", "")
    return name[:160] or "attachment"
