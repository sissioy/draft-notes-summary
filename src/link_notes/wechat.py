from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .constants import MODES
from .queue import QueueStore


MANIFEST_VERSION = 2
SUPPORTED_MANIFEST_VERSIONS = {1, 2}
MAX_CAPTURES_PER_RUN = 100
IMAGE_SUFFIXES = {".gif", ".heic", ".jpeg", ".jpg", ".png", ".webp"}


@dataclass(frozen=True)
class WechatImportResult:
    run_id: str
    imported: int
    duplicates: int
    failed: int
    report_path: Path
    task_ids: tuple[str, ...] = ()


def load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("wechat manifest must be a JSON object")
    schema_version = int(data.get("schema_version", 0))
    if schema_version not in SUPPORTED_MANIFEST_VERSIONS:
        raise ValueError("manifest schema_version must be 1 or 2")

    run_id = str(data.get("run_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        raise ValueError("wechat manifest has invalid run_id")
    scan_mode = str(data.get("scan_mode") or "").strip()
    if scan_mode not in {"history", "incremental", "chatbot"}:
        raise ValueError("manifest has invalid scan_mode")
    if schema_version == 1 and scan_mode == "chatbot":
        raise ValueError("manifest v1 does not support chatbot scan_mode")
    source = str(data.get("source") or "wechat").strip()
    if source not in {"wechat", "feishu"}:
        raise ValueError("manifest has invalid source")
    bundle_id = str(data.get("bundle_id") or "").strip()
    if source == "feishu" and not bundle_id:
        raise ValueError("feishu manifest is missing bundle_id")

    raw_captures = data.get("captures")
    if not isinstance(raw_captures, list):
        raise ValueError("wechat manifest captures must be a list")
    if len(raw_captures) > MAX_CAPTURES_PER_RUN:
        raise ValueError(f"wechat manifest cannot contain more than {MAX_CAPTURES_PER_RUN} captures")

    captures = [_normalize_capture(item, schema_version=schema_version) for item in raw_captures]
    for capture in captures:
        if not capture["bundle_id"]:
            capture["bundle_id"] = bundle_id
    return {
        "schema_version": MANIFEST_VERSION,
        "run_id": run_id,
        "scan_mode": scan_mode,
        "source": source,
        "bundle_id": bundle_id,
        "history_complete": bool(data.get("history_complete", False)),
        "oldest_anchor": str(data.get("oldest_anchor") or "").strip(),
        "newest_anchor": str(data.get("newest_anchor") or "").strip(),
        "captures": captures,
    }


def write_normalized_manifest(source: Path, target: Path) -> dict[str, Any]:
    data = load_manifest(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_json(target, data)
    return data


def capture_fingerprint(capture: dict[str, Any]) -> str:
    attachment_hashes = []
    for raw in capture.get("attachments", []):
        path = Path(str(raw)).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"wechat attachment does not exist: {path}")
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            raise ValueError(f"wechat attachment is not a supported image: {path.name}")
        attachment_hashes.append(_sha256(path))
    payload = {
        "created_at": str(capture.get("created_at") or "").strip(),
        "source_type": str(capture.get("source_type") or "").strip(),
        "text": _normalize_text(str(capture.get("text") or "")),
        "urls": [
            str(item).strip()
            for item in capture.get("urls", [])
            if str(item).strip()
        ],
        "sequence": int(capture.get("sequence", 0)),
        "attachments": attachment_hashes,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class ManifestImporter:
    def __init__(
        self,
        queue: QueueStore,
        source: str = "wechat",
        state_root: Path | None = None,
    ):
        self.queue = queue
        self.source = source
        self.root = state_root or queue.root / source
        self.state_path = self.root / "state.json"
        self.runs = self.root / "runs"

    def import_manifest(self, manifest_path: Path) -> WechatImportResult:
        self.queue.init_dirs()
        self.runs.mkdir(parents=True, exist_ok=True)
        manifest = load_manifest(manifest_path)
        source = manifest["source"]
        if source != self.source:
            self.source = source
            self.root = self.queue.root / source
            self.state_path = self.root / "state.json"
            self.runs = self.root / "runs"
            self.runs.mkdir(parents=True, exist_ok=True)
        state = self._load_state()
        known = set(state["fingerprints"])
        imported = []
        duplicates = []
        failures = []

        for capture in manifest["captures"]:
            fingerprint = capture["fingerprint"]
            if fingerprint in known or self._task_exists(fingerprint):
                duplicates.append(fingerprint)
                known.add(fingerprint)
                continue
            try:
                task_id = self._enqueue(capture)
            except Exception as exc:
                failures.append({"fingerprint": fingerprint, "error": str(exc)})
                continue
            imported.append({"id": task_id, "fingerprint": fingerprint})
            known.add(fingerprint)

        state.update(
            {
                "fingerprints": sorted(known),
                "last_run_id": manifest["run_id"],
                "oldest_anchor": manifest["oldest_anchor"] or state.get("oldest_anchor", ""),
                "newest_anchor": manifest["newest_anchor"] or state.get("newest_anchor", ""),
                "history_complete": bool(state.get("history_complete")) or manifest["history_complete"],
            }
        )
        _write_json(self.state_path, state)

        report = {
            "schema_version": MANIFEST_VERSION,
            "run_id": manifest["run_id"],
            "scan_mode": manifest["scan_mode"],
            "source": source,
            "bundle_id": manifest["bundle_id"],
            "imported": imported,
            "duplicates": duplicates,
            "failures": failures,
            "history_complete": state["history_complete"],
            "oldest_anchor": state["oldest_anchor"],
            "newest_anchor": state["newest_anchor"],
        }
        report_path = _unique_path(self.runs / f"{manifest['run_id']}.json")
        _write_json(report_path, report)
        for item in failures:
            self._append_failure(
                {
                    "run_id": manifest["run_id"],
                    "fingerprint": item["fingerprint"],
                    "url": "",
                    "error": item["error"],
                    "created_at": datetime.now().astimezone().isoformat(),
                }
            )
        return WechatImportResult(
            run_id=manifest["run_id"],
            imported=len(imported),
            duplicates=len(duplicates),
            failed=len(failures),
            report_path=report_path,
            task_ids=tuple(item["id"] for item in imported),
        )

    def record_processing_failure(self, task_id: str, url: str, error: str) -> None:
        self._append_failure(
            {
                "task_id": task_id,
                "url": url,
                "error": error,
                "created_at": datetime.now().astimezone().isoformat(),
            }
        )

    def _append_failure(self, item: dict[str, str]) -> None:
        path = self.root / "failures.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        except (json.JSONDecodeError, OSError):
            data = []
        if not isinstance(data, list):
            data = []
        key = (item.get("task_id", ""), item.get("fingerprint", ""), item.get("error", ""))
        existing = {
            (value.get("task_id", ""), value.get("fingerprint", ""), value.get("error", ""))
            for value in data
            if isinstance(value, dict)
        }
        if key not in existing:
            data.append(item)
        _write_json(path, data)
        lines = ["# 待人工处理", ""]
        for value in data:
            lines.extend(
                [
                    f"## {value.get('task_id') or value.get('fingerprint') or '未知任务'}",
                    "",
                    f"- URL: {value.get('url', '')}",
                    f"- 时间: {value.get('created_at', '')}",
                    f"- 原因: {value.get('error', '')}",
                    "",
                ]
            )
        manual = self.root / "manual" / "待人工处理链接.md"
        manual.parent.mkdir(parents=True, exist_ok=True)
        manual.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")

    def _enqueue(self, capture: dict[str, Any]) -> str:
        fingerprint = capture["fingerprint"]
        prefix = "FS" if self.source == "feishu" else "WX"
        task_id = f"{prefix}-{fingerprint[:20]}"
        relative_attachments = []
        asset_dir = self.queue.assets / task_id
        for index, raw in enumerate(capture["attachments"], 1):
            source = Path(raw).expanduser().resolve()
            if not source.is_file():
                raise ValueError(f"wechat attachment does not exist: {source}")
            if source.suffix.lower() not in IMAGE_SUFFIXES:
                raise ValueError(f"wechat attachment is not a supported image: {source.name}")
            asset_dir.mkdir(parents=True, exist_ok=True)
            target = asset_dir / f"{index:02d}-{_safe_filename(source.name)}"
            shutil.copy2(source, target)
            relative_attachments.append(str(target.relative_to(self.queue.root)))

        task = {
            "id": task_id,
            "created_at": capture["created_at"],
            "mode": capture["mode"],
            "source_type": capture["source_type"],
            "url": capture["url"],
            "urls": capture["urls"],
            "text": capture["text"],
            "attachments": relative_attachments,
            "status": "pending",
            "source": self.source,
            "source_fingerprint": fingerprint,
            "bundle_id": capture["bundle_id"],
            "source_message_id": capture["source_message_id"],
            "mode_selected_at": capture["mode_selected_at"],
            "ingest_warnings": [
                "图片资源未取得"
                for _ in capture["resource_failures"]
            ],
            "verification_needed": False,
            "mode_reason": "",
        }
        target = self.queue.pending / f"{task_id}.json"
        _write_json(target, task)
        return task_id

    def _task_exists(self, fingerprint: str) -> bool:
        prefix = "FS" if self.source == "feishu" else "WX"
        task_id = f"{prefix}-{fingerprint[:20]}.json"
        return any(
            (folder / task_id).exists()
            for folder in [
                self.queue.pending,
                self.queue.processing,
                self.queue.done,
                self.queue.failed,
                self.queue.retryable,
            ]
        )

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return {
                "schema_version": MANIFEST_VERSION,
                "fingerprints": [],
                "last_run_id": "",
                "oldest_anchor": "",
                "newest_anchor": "",
                "history_complete": False,
            }
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        fingerprints = data.get("fingerprints", [])
        if not isinstance(fingerprints, list):
            raise ValueError("wechat state fingerprints must be a list")
        return {
            "schema_version": MANIFEST_VERSION,
            "fingerprints": [str(item) for item in fingerprints],
            "last_run_id": str(data.get("last_run_id") or ""),
            "oldest_anchor": str(data.get("oldest_anchor") or ""),
            "newest_anchor": str(data.get("newest_anchor") or ""),
            "history_complete": bool(data.get("history_complete", False)),
        }


class WechatImporter(ManifestImporter):
    pass


def _normalize_capture(raw: Any, schema_version: int = MANIFEST_VERSION) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("wechat capture must be a JSON object")
    created_at = str(raw.get("created_at") or "").strip()
    if not created_at:
        raise ValueError("wechat capture is missing created_at")
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"wechat capture has invalid created_at: {created_at}") from exc

    text = _normalize_text(str(raw.get("text") or ""))
    urls_raw = raw.get("urls", [])
    if not isinstance(urls_raw, list):
        raise ValueError("manifest capture urls must be a list")
    urls = []
    for item in urls_raw:
        value = str(item).strip()
        if value and value not in urls:
            urls.append(value)
    url = str(raw.get("url") or "").strip()
    if url and not urls:
        urls = [url]
    if not url and urls:
        url = urls[0]
    attachments = raw.get("attachments", [])
    if not isinstance(attachments, list):
        raise ValueError("wechat capture attachments must be a list")
    attachments = [str(Path(str(item)).expanduser().resolve()) for item in attachments]
    sequence = int(raw.get("sequence", 0))
    if sequence < 0:
        raise ValueError("wechat capture sequence cannot be negative")

    source_type = str(raw.get("source_type") or raw.get("type") or "").strip()
    if not source_type:
        source_type = _source_type(bool(text), bool(url), bool(attachments))
    if source_type not in {"text", "url", "image", "mixed"}:
        raise ValueError(f"wechat capture has invalid source_type: {source_type}")
    if not text and not urls and not attachments:
        raise ValueError("wechat capture has no supported content")

    capture = {
        "created_at": created_at,
        "source_type": source_type,
        "text": text,
        "url": url,
        "urls": urls,
        "attachments": attachments,
        "sequence": sequence,
        "bundle_id": str(raw.get("bundle_id") or "").strip(),
        "source_message_id": str(raw.get("source_message_id") or "").strip(),
        "mode": str(raw.get("mode") or "auto").strip(),
        "mode_selected_at": str(raw.get("mode_selected_at") or "").strip(),
        "capture_id": str(raw.get("capture_id") or "").strip(),
        "raw_message": raw.get("raw_message") if isinstance(raw.get("raw_message"), dict) else {},
        "resource_failures": [
            str(item)
            for item in raw.get("resource_failures", [])
            if str(item).strip()
        ] if isinstance(raw.get("resource_failures", []), list) else [],
    }
    if capture["mode"] not in {*MODES, "auto"}:
        raise ValueError(f"wechat capture has invalid mode: {capture['mode']}")
    fingerprint = capture_fingerprint(capture)
    supplied = str(raw.get("fingerprint") or "").strip()
    if supplied and supplied != fingerprint:
        raise ValueError("wechat capture fingerprint does not match its content")
    capture["fingerprint"] = fingerprint
    return capture


def _source_type(has_text: bool, has_url: bool, has_attachments: bool) -> str:
    if int(has_text) + int(has_url) + int(has_attachments) > 1:
        return "mixed"
    if has_attachments:
        return "image"
    if has_url:
        return "url"
    return "text"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_text(value: str) -> str:
    return "\n".join(line.strip() for line in value.replace("\r\n", "\n").splitlines() if line.strip())


def _safe_filename(value: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|#\n\r\t]", "_", value).strip(". ")
    return name[:100] or f"image-{uuid.uuid4().hex[:8]}.jpg"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 1000):
        candidate = path.with_name(f"{path.stem}-{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"cannot create unique report path for {path}")
