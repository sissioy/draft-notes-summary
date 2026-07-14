from __future__ import annotations

import json
import hashlib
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
                    folder = root / "input" / capture_id / str(attachment["id"])
                    folder.mkdir(parents=True, exist_ok=True)
                    filename = safe_remote_filename(str(attachment.get("filename") or attachment["id"]))
                    path = folder / filename
                    temp = path.with_suffix(path.suffix + ".part")
                    url = str(attachment["download_url"])
                    if url.startswith("/"):
                        url = self.config.base_url + url
                    with client.stream("GET", url, headers=self.headers) as response:
                        response.raise_for_status()
                        digest = hashlib.sha256()
                        size = 0
                        with temp.open("wb") as output:
                            for chunk in response.iter_bytes():
                                output.write(chunk)
                                digest.update(chunk)
                                size += len(chunk)
                    if size != int(attachment["size_bytes"]) or digest.hexdigest() != attachment["sha256"]:
                        temp.unlink(missing_ok=True)
                        raise RuntimeError(f"attachment integrity check failed: {attachment['id']}")
                    temp.replace(path)
                    paths.setdefault(capture_id, []).append(path)
        return paths

    def upload_result(
        self,
        batch_id: str,
        lease_id: str,
        bundle: Path,
        manifest: dict[str, Any],
    ) -> None:
        digest = hashlib.sha256()
        with bundle.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        bundle_sha256 = digest.hexdigest()
        with bundle.open("rb") as source, httpx.Client(timeout=600) as client:
            response = client.post(
                f"{self.config.base_url}/api/v1/batches/{batch_id}/result",
                headers=self.headers,
                data={
                    "manifest": json.dumps(manifest, ensure_ascii=False),
                    "worker_id": self.config.worker_id,
                    "lease_id": lease_id,
                    "bundle_sha256": bundle_sha256,
                },
                files={"bundle": (bundle.name, source, "application/zip")},
            )
            _raise_for_lease(response)

    def heartbeat(self, batch_id: str, lease_id: str, stage: str) -> None:
        with httpx.Client(timeout=60) as client:
            response = client.post(
                f"{self.config.base_url}/api/v1/batches/{batch_id}/heartbeat",
                headers=self.headers,
                json={"worker_id": self.config.worker_id, "lease_id": lease_id, "stage": stage},
            )
            _raise_for_lease(response)

    def report_failure(
        self,
        batch_id: str,
        lease_id: str,
        stage: str,
        error: str,
        retryable: bool = True,
    ) -> None:
        with httpx.Client(timeout=60) as client:
            response = client.post(
                f"{self.config.base_url}/api/v1/batches/{batch_id}/failure",
                headers=self.headers,
                json={
                    "worker_id": self.config.worker_id,
                    "lease_id": lease_id,
                    "stage": stage,
                    "error": error,
                    "retryable": retryable,
                },
            )
            _raise_for_lease(response)


def safe_remote_filename(value: str) -> str:
    name = Path(value).name.replace("\x00", "")
    return name[:160] or "attachment"


class LeaseLostError(RuntimeError):
    pass


def _raise_for_lease(response: httpx.Response) -> None:
    if response.status_code == 409:
        raise LeaseLostError("batch lease is no longer owned by this worker")
    response.raise_for_status()
