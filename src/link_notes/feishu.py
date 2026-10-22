from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Config, FeishuConfig
from .constants import MODES
from .queue import QueueStore
from .wechat import IMAGE_SUFFIXES, ManifestImporter


SUPPORTED_MESSAGE_TYPES = {"text", "post", "image"}
URL_PATTERN = re.compile(
    r"https?://[^\s<>()\[\]{}\"'，。；：！？]+",
    re.IGNORECASE,
)


class FeishuRetryableError(RuntimeError):
    pass


@dataclass(frozen=True)
class FeishuResource:
    type: str
    file_key: str
    file_name: str


@dataclass(frozen=True)
class FeishuInbound:
    event_id: str
    message_id: str
    created_at: str
    chat_id: str
    chat_type: str
    sender_id: str
    content_type: str
    text: str
    resources: tuple[FeishuResource, ...]
    raw_message: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_sdk_message(cls, message: Any) -> "FeishuInbound":
        raw = getattr(message, "raw", {}) or {}
        header = raw.get("header", {}) if isinstance(raw, dict) else {}
        event_id = str(header.get("event_id") or "")
        message_id = str(getattr(message, "message_id", "") or getattr(message, "id", ""))
        if not event_id:
            event_id = message_id
        created = int(getattr(message, "create_time", 0) or 0)
        if created > 10_000_000_000:
            created //= 1000
        created_at = datetime.fromtimestamp(
            created or datetime.now().timestamp(),
            timezone.utc,
        ).astimezone().isoformat()
        content_type = str(getattr(message, "raw_content_type", "") or "")
        text = str(getattr(message, "content_text", "") or "").strip()
        if content_type == "image":
            text = ""
        resources = tuple(
            FeishuResource(
                type=str(getattr(item, "type", "") or ""),
                file_key=str(getattr(item, "file_key", "") or ""),
                file_name=str(getattr(item, "file_name", "") or ""),
            )
            for item in (getattr(message, "resources", None) or [])
            if getattr(item, "file_key", None)
        )
        return cls(
            event_id=event_id,
            message_id=message_id,
            created_at=created_at,
            chat_id=str(getattr(message, "chat_id", "") or ""),
            chat_type=str(getattr(message, "chat_type", "") or ""),
            sender_id=str(getattr(message, "sender_id", "") or ""),
            content_type=content_type,
            text=text,
            resources=resources,
            raw_message=raw if isinstance(raw, dict) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "message_id": self.message_id,
            "created_at": self.created_at,
            "chat_id": self.chat_id,
            "chat_type": self.chat_type,
            "sender_id": self.sender_id,
            "content_type": self.content_type,
            "text": self.text,
            "resources": [
                {
                    "type": item.type,
                    "file_key": item.file_key,
                    "file_name": item.file_name,
                }
                for item in self.resources
            ],
            "raw_message": self.raw_message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FeishuInbound":
        return cls(
            event_id=str(data["event_id"]),
            message_id=str(data["message_id"]),
            created_at=str(data["created_at"]),
            chat_id=str(data["chat_id"]),
            chat_type=str(data["chat_type"]),
            sender_id=str(data["sender_id"]),
            content_type=str(data["content_type"]),
            text=str(data.get("text", "")),
            resources=tuple(
                FeishuResource(
                    type=str(item["type"]),
                    file_key=str(item["file_key"]),
                    file_name=str(item.get("file_name", "")),
                )
                for item in data.get("resources", [])
            ),
            raw_message=data.get("raw_message", {})
            if isinstance(data.get("raw_message"), dict)
            else {},
        )


@dataclass(frozen=True)
class AcceptResult:
    reply: str
    bound: bool = False
    bundle_id: str = ""
    capture_ids: tuple[str, ...] = ()


class FeishuBundleStore:
    def __init__(
        self,
        queue: QueueStore,
        max_messages: int = 100,
        max_attachment_bytes: int = 20 * 1024 * 1024,
    ):
        self.queue = queue
        self.max_messages = max_messages
        self.max_attachment_bytes = max_attachment_bytes
        self.root = queue.root / "chatbot" / "feishu"
        self.inbox = self.root / "inbox"
        self.inbox_done = self.root / "inbox_done"
        self.open_root = self.root / "open"
        self.sealed = self.root / "sealed"
        self.cancelled = self.root / "cancelled"
        self.batches = self.root / "batches"
        self.media = self.root / "media"
        self.message_failures = self.root / "failures" / "messages"
        self.seen_events = self.root / "seen" / "events"
        self.seen_messages = self.root / "seen" / "messages"
        self.binding_path = self.root / "binding.json"
        self.current_path = self.open_root / "current.json"

    def init_dirs(self) -> None:
        self.queue.init_dirs()
        for path in [
            self.inbox,
            self.inbox_done,
            self.open_root,
            self.sealed,
            self.cancelled,
            self.batches,
            self.media,
            self.message_failures,
            self.seen_events,
            self.seen_messages,
        ]:
            path.mkdir(parents=True, exist_ok=True)

    def binding(self) -> dict[str, str] | None:
        if not self.binding_path.exists():
            return None
        data = json.loads(self.binding_path.read_text(encoding="utf-8"))
        return {
            "open_id": str(data.get("open_id", "")),
            "chat_id": str(data.get("chat_id", "")),
        }

    def bind(self, sender_id: str, chat_id: str) -> bool:
        existing = self.binding()
        if existing:
            return existing["open_id"] == sender_id
        _write_json(
            self.binding_path,
            {
                "open_id": sender_id,
                "chat_id": chat_id,
                "bound_at": datetime.now().astimezone().isoformat(),
            },
        )
        return True

    def stage(self, message: FeishuInbound) -> bool:
        if not self.inbox.is_dir():
            self.init_dirs()
        if message.chat_type != "p2p" or not message.message_id:
            return False
        lock_path = self.root / "stage.lock"
        with lock_path.open("a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            return self._stage_locked(message)

    def _stage_locked(self, message: FeishuInbound) -> bool:
        event_key = _digest(message.event_id or message.message_id)
        message_key = _digest(message.message_id)
        if (self.seen_events / event_key).exists() or (self.seen_messages / message_key).exists():
            return False
        target = self.inbox / f"{message_key}.json"
        _write_json(target, message.to_dict())
        (self.seen_events / event_key).touch(exist_ok=True)
        (self.seen_messages / message_key).touch(exist_ok=True)
        return True

    def pending_messages(self) -> list[Path]:
        return sorted(
            self.inbox.glob("*.json"),
            key=lambda item: (item.stat().st_mtime_ns, item.name),
        )

    def load_message(self, path: Path) -> FeishuInbound:
        return FeishuInbound.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def finish_message(self, path: Path) -> None:
        self.inbox_done.mkdir(parents=True, exist_ok=True)
        target = self.inbox_done / path.name
        if target.exists():
            target = self.inbox_done / f"{path.stem}-{uuid.uuid4().hex[:8]}.json"
        path.replace(target)

    def fail_message(self, path: Path, error: str) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["error"] = error
        data["failed_at"] = datetime.now().astimezone().isoformat()
        target = self.message_failures / path.name
        _write_json(target, data)
        path.unlink(missing_ok=True)

    def retry_message(self, path: Path, error: str) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        attempts = int(data.get("retry_count", 0)) + 1
        data.update(
            {
                "error": error,
                "failed_at": datetime.now().astimezone().isoformat(),
                "retryable": True,
                "retry_count": attempts,
                "next_retry_at": (
                    datetime.now().astimezone()
                    + timedelta(seconds=min(300, 15 * attempts))
                ).isoformat(),
            }
        )
        target = self.message_failures / path.name
        _write_json(target, data)
        path.unlink(missing_ok=True)

    def recover_retryable_messages(self) -> int:
        recovered = 0
        now = datetime.now().astimezone()
        for path in sorted(self.message_failures.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            legacy_download_failure = "download failed" in str(data.get("error", ""))
            if not data.get("retryable") and not legacy_download_failure:
                continue
            raw_next = str(data.get("next_retry_at") or "")
            if raw_next:
                try:
                    if datetime.fromisoformat(raw_next) > now:
                        continue
                except ValueError:
                    pass
            target = self.inbox / path.name
            if target.exists():
                continue
            path.replace(target)
            recovered += 1
        return recovered

    def accept(
        self,
        message: FeishuInbound,
        attachments: list[Path],
        bind_only: bool = False,
        resource_failures: list[str] | None = None,
    ) -> AcceptResult:
        resource_failures = resource_failures or []
        binding = self.binding()
        command = message.text.strip() if message.content_type in {"text", "post"} else ""
        if binding is None:
            if command != "#绑定":
                return AcceptResult("尚未绑定。请先运行 bind 命令并私聊发送 #绑定。")
            if self.bind(message.sender_id, message.chat_id):
                return AcceptResult("绑定成功。现在可以发送文字、图片和链接。", bound=True)
            return AcceptResult("绑定失败。")
        if message.sender_id != binding["open_id"] or message.chat_id != binding["chat_id"]:
            return AcceptResult("")
        if bind_only:
            return AcceptResult("机器人已经绑定。", bound=True)
        if command == "#绑定":
            return AcceptResult("机器人已经绑定。")
        if command == "#状态":
            return AcceptResult(self.status_text())
        if command == "#取消":
            count = self.cancel_current()
            if count:
                return AcceptResult(f"已取消当前批次，共 {count} 条资料。")
            return AcceptResult("当前没有待取消的批次。")
        if command == "#完成":
            awaiting = self.awaiting_mode()
            if awaiting:
                return AcceptResult(
                    f"还有 {len(awaiting)} 条资料未选择处理模式，暂不能封包。",
                    capture_ids=tuple(item["capture_id"] for item in awaiting),
                )
            result = self.seal_current(message)
            if result is None:
                return AcceptResult("当前批次为空，请先发送资料。")
            return AcceptResult(
                f"批次 {result['bundle_id']} 已入队，共 {result['capture_count']} 条资料。",
                bundle_id=str(result["bundle_id"]),
            )
        urls = extract_urls_from_message(message)
        if message.content_type not in SUPPORTED_MESSAGE_TYPES and not urls:
            return AcceptResult(
                f"暂不支持 {message.content_type or 'unknown'} 消息，只接收文字、富文本和图片。"
            )
        unsupported = [item for item in message.resources if item.type != "image"]
        if unsupported:
            return AcceptResult("消息含暂不支持的附件类型，本条未收件。")
        if not message.text and not attachments:
            return AcceptResult("本条没有可收取的文字、链接或图片。")
        current = self._current_bundle(create=True)
        captures = sorted((current / "captures").glob("*.json"))
        if len(captures) >= self.max_messages:
            return AcceptResult(
                f"当前批次已达 {self.max_messages} 条上限，请先发送 #完成。"
            )
        for attachment in attachments:
            if attachment.stat().st_size > self.max_attachment_bytes:
                return AcceptResult(
                    f"图片 {attachment.name} 超过附件大小限制，本条未收件。"
                )
        non_url_text = URL_PATTERN.sub("", message.text).strip()
        source_type = _source_type(bool(non_url_text), bool(urls), bool(attachments))
        sequence = len(captures)
        capture_id = f"FSC-{_digest(message.message_id)[:20]}"
        capture = {
            "capture_id": capture_id,
            "created_at": message.created_at,
            "source_type": source_type,
            "text": message.text,
            "url": urls[0] if urls else "",
            "urls": urls,
            "attachments": [str(path.resolve()) for path in attachments],
            "sequence": sequence,
            "bundle_id": current.name,
            "source_message_id": message.message_id,
            "status": "awaiting_mode",
            "mode": "",
            "mode_selected_at": "",
            "mode_card_message_id": "",
            "mode_selected_by": "",
            "raw_message": message.raw_message,
            "resource_failures": resource_failures,
        }
        target = current / "captures" / f"{sequence:03d}-{_digest(message.message_id)[:12]}.json"
        if target.exists():
            existing = json.loads(target.read_text(encoding="utf-8"))
            return AcceptResult(
                f"本条已收件，当前批次共 {len(captures)} 条。",
                capture_ids=(str(existing.get("capture_id") or capture_id),),
            )
        _write_json(target, capture)
        degraded = (
            f" 其中 {len(resource_failures)} 个图片资源待重试。"
            if resource_failures
            else ""
        )
        return AcceptResult(
            f"已收件，当前批次共 {sequence + 1} 条。请选择处理模式。{degraded}",
            capture_ids=(capture_id,),
        )

    def awaiting_mode(self) -> list[dict[str, Any]]:
        current = self._current_bundle(create=False)
        if current is None:
            return []
        result = []
        for path in sorted((current / "captures").glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("status") != "ready" or data.get("mode") not in MODES:
                result.append(data)
        return result

    def capture(self, capture_id: str) -> tuple[Path, dict[str, Any]] | None:
        current = self._current_bundle(create=False)
        if current is None:
            return None
        for path in (current / "captures").glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("capture_id") == capture_id:
                return path, data
        return None

    def record_mode_card(self, capture_id: str, card_message_id: str) -> bool:
        found = self.capture(capture_id)
        if found is None:
            return False
        path, data = found
        existing = str(data.get("mode_card_message_id") or "")
        if existing and existing != card_message_id:
            return False
        data["mode_card_message_id"] = card_message_id
        _write_json(path, data)
        return True

    def select_mode(
        self,
        capture_id: str,
        mode: str,
        operator_id: str,
        chat_id: str,
        card_message_id: str,
        bundle_id: str,
    ) -> dict[str, Any]:
        if mode not in MODES:
            raise ValueError("无效的处理模式")
        binding = self.binding()
        if (
            binding is None
            or binding["open_id"] != operator_id
            or binding["chat_id"] != chat_id
        ):
            raise PermissionError("无权修改这条资料")
        current = self._current_bundle(create=False)
        if current is None or current.name != bundle_id:
            raise ValueError("该批次已经封包或取消")
        found = self.capture(capture_id)
        if found is None:
            raise ValueError("找不到对应资料")
        path, data = found
        expected_card = str(data.get("mode_card_message_id") or "")
        if not expected_card or expected_card != card_message_id:
            raise PermissionError("卡片与资料不匹配")
        selected_at = datetime.now().astimezone().isoformat()
        if data.get("mode") == mode and data.get("status") == "ready":
            return data
        data.update(
            {
                "status": "ready",
                "mode": mode,
                "mode_selected_at": selected_at,
                "mode_selected_by": operator_id,
            }
        )
        _write_json(path, data)
        return data

    def seal_current(self, command: FeishuInbound) -> dict[str, Any] | None:
        current = self._current_bundle(create=False)
        if current is None:
            return None
        capture_paths = sorted((current / "captures").glob("*.json"))
        if not capture_paths:
            return None
        bundle_id = current.name
        captures = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in capture_paths
        ]
        manifest = {
            "schema_version": 2,
            "run_id": bundle_id,
            "scan_mode": "chatbot",
            "source": "feishu",
            "bundle_id": bundle_id,
            "history_complete": False,
            "captures": captures,
        }
        manifest_path = current / "manifest.json"
        _write_json(manifest_path, manifest)
        sealed_path = self.sealed / bundle_id
        self.sealed.mkdir(parents=True, exist_ok=True)
        current.replace(sealed_path)
        self.current_path.unlink(missing_ok=True)
        importer = ManifestImporter(
            self.queue,
            source="feishu",
            state_root=self.root,
        )
        imported = importer.import_manifest(sealed_path / "manifest.json")
        task_ids = existing_task_ids(
            self.queue,
            load_manifest_captures(sealed_path / "manifest.json"),
        )
        import_errors = _import_errors(imported.report_path)
        resource_warnings = [
            (
                f"{capture.get('capture_id') or capture.get('source_message_id')}: "
                f"{len(capture.get('resource_failures', []))} 个图片资源未取得"
            )
            for capture in captures
            if capture.get("resource_failures")
        ]
        report = {
            "bundle_id": bundle_id,
            "chat_id": command.chat_id,
            "sender_id": command.sender_id,
            "capture_count": len(captures),
            "task_ids": task_ids,
            "duplicate_count": imported.duplicates,
            "import_failed": imported.failed,
            "status": "queued" if task_ids else ("failed" if imported.failed else "complete"),
            "note_titles": [],
            "errors": import_errors + resource_warnings,
            "notified": False,
            "created_at": datetime.now().astimezone().isoformat(),
        }
        _write_json(self.batches / f"{bundle_id}.json", report)
        return report

    def recover_sealed(self) -> None:
        for path in sorted(self.sealed.glob("*/manifest.json")):
            bundle_id = path.parent.name
            if (self.batches / f"{bundle_id}.json").exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            command = FeishuInbound(
                event_id="recovery",
                message_id="recovery",
                created_at=datetime.now().astimezone().isoformat(),
                chat_id=str(data.get("chat_id", "")),
                chat_type="p2p",
                sender_id=str(data.get("sender_id", "")),
                content_type="text",
                text="#完成",
                resources=(),
            )
            importer = ManifestImporter(self.queue, "feishu", self.root)
            result = importer.import_manifest(path)
            task_ids = existing_task_ids(self.queue, load_manifest_captures(path))
            import_errors = _import_errors(result.report_path)
            resource_warnings = [
                (
                    f"{capture.get('capture_id') or capture.get('source_message_id')}: "
                    f"{len(capture.get('resource_failures', []))} 个图片资源未取得"
                )
                for capture in data.get("captures", [])
                if capture.get("resource_failures")
            ]
            binding = self.binding() or {}
            _write_json(
                self.batches / f"{bundle_id}.json",
                {
                    "bundle_id": bundle_id,
                    "chat_id": command.chat_id or binding.get("chat_id", ""),
                    "sender_id": command.sender_id or binding.get("open_id", ""),
                    "capture_count": len(data.get("captures", [])),
                    "task_ids": task_ids,
                    "duplicate_count": result.duplicates,
                    "import_failed": result.failed,
                    "status": "queued" if task_ids else ("failed" if result.failed else "complete"),
                    "note_titles": [],
                    "errors": import_errors + resource_warnings,
                    "notified": False,
                    "created_at": datetime.now().astimezone().isoformat(),
                },
            )

    def cancel_current(self) -> int:
        current = self._current_bundle(create=False)
        if current is None:
            return 0
        count = len(list((current / "captures").glob("*.json")))
        target = self.cancelled / current.name
        self.cancelled.mkdir(parents=True, exist_ok=True)
        current.replace(target)
        self.current_path.unlink(missing_ok=True)
        return count

    def status_text(self) -> str:
        current = self._current_bundle(create=False)
        captures = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((current / "captures").glob("*.json"))
        ] if current else []
        count = len(captures)
        selected = sum(
            item.get("status") == "ready" and item.get("mode") in MODES
            for item in captures
        )
        current_text = f"当前批次 {count} 条，已选择 {selected} 条，待选择 {count - selected} 条"
        reports = sorted(self.batches.glob("*.json"), key=lambda item: item.stat().st_mtime)
        if not reports:
            return f"{current_text}；尚无已封包任务。"
        latest = json.loads(reports[-1].read_text(encoding="utf-8"))
        return (
            f"{current_text}；最近批次 {latest['bundle_id']} "
            f"状态 {latest['status']}。"
        )

    def pending_notifications(self) -> list[tuple[Path, dict[str, Any]]]:
        result = []
        for path in sorted(self.batches.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("status") in {"complete", "partial", "failed"} and not data.get("notified"):
                result.append((path, data))
        return result

    def mark_notified(self, path: Path, data: dict[str, Any]) -> None:
        data["notified"] = True
        data["notified_at"] = datetime.now().astimezone().isoformat()
        _write_json(path, data)

    def _current_bundle(self, create: bool) -> Path | None:
        if self.current_path.exists():
            data = json.loads(self.current_path.read_text(encoding="utf-8"))
            path = self.open_root / str(data["bundle_id"])
            if path.is_dir():
                return path
            self.current_path.unlink(missing_ok=True)
        if not create:
            return None
        bundle_id = f"FSB-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        path = self.open_root / bundle_id
        (path / "captures").mkdir(parents=True, exist_ok=True)
        _write_json(self.current_path, {"bundle_id": bundle_id})
        return path


class FeishuBot:
    def __init__(self, config: Config, bind_only: bool = False, channel: Any = None):
        self.config = config
        self.bind_only = bind_only
        self.queue = QueueStore(
            config.paths.queue_root,
            config.paths.mweb_root,
            config.mweb.categories,
        )
        self.store = FeishuBundleStore(
            self.queue,
            config.chatbot.max_bundle_messages,
            config.chatbot.max_attachment_bytes,
        )
        if channel is None:
            app_id, app_secret = load_feishu_credentials(config.chatbot.feishu)
            try:
                from lark_oapi.channel import FeishuChannel
            except ImportError as exc:
                raise RuntimeError("缺少 lark-oapi，请安装项目依赖") from exc
            channel = FeishuChannel(app_id=app_id, app_secret=app_secret)
        self.channel = channel
        self.bound = asyncio.Event()

    async def run(self) -> None:
        self.store.init_dirs()
        lock_path = self.store.root / "receiver.lock"
        lock_file = lock_path.open("a+")
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_file.close()
            raise RuntimeError("飞书收件服务已经在运行") from exc
        try:
            await self._run_locked()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

    async def _run_locked(self) -> None:
        self.store.recover_sealed()
        self.store.recover_retryable_messages()
        if not self.bind_only and self.store.binding() is None:
            raise RuntimeError("飞书机器人尚未绑定，请先运行 link-notes bot feishu bind")
        if self.bind_only and self.store.binding() is not None:
            raise RuntimeError("飞书机器人已经绑定")
        self.channel.on("message", self._on_message)
        self.channel.on("cardAction", self._on_card_action)
        consumer = asyncio.create_task(self._consume())
        notifier = asyncio.create_task(self._notify())
        try:
            if self.bind_only:
                await self.channel.start_background()
                await self.bound.wait()
            else:
                await self.channel.connect()
        finally:
            consumer.cancel()
            notifier.cancel()
            await asyncio.gather(consumer, notifier, return_exceptions=True)
            await self.channel.disconnect()

    async def _on_message(self, message: Any) -> None:
        inbound = FeishuInbound.from_sdk_message(message)
        binding = self.store.binding()
        if binding is None:
            if not self.bind_only or inbound.text.strip() != "#绑定":
                return
        elif (
            inbound.sender_id != binding["open_id"]
            or inbound.chat_id != binding["chat_id"]
        ):
            return
        self.store.stage(inbound)

    async def _on_card_action(self, event: Any) -> None:
        value = getattr(getattr(event, "action", None), "value", None)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = {}
        if not isinstance(value, dict) or value.get("action") != "select_mode":
            return
        operator = str(getattr(getattr(event, "operator", None), "open_id", "") or "")
        chat_id = str(getattr(event, "chat_id", "") or "")
        card_message_id = str(getattr(event, "message_id", "") or "")
        try:
            capture = self.store.select_mode(
                capture_id=str(value.get("capture_id") or ""),
                mode=str(value.get("mode") or ""),
                operator_id=operator,
                chat_id=chat_id,
                card_message_id=card_message_id,
                bundle_id=str(value.get("bundle_id") or ""),
            )
            await self._update_mode_card(card_message_id, capture)
        except (PermissionError, ValueError) as exc:
            if chat_id:
                try:
                    await self.channel.send(
                        chat_id,
                        {"text": f"模式选择未保存：{exc}"},
                        {"uuid": f"mode-error-{_digest(card_message_id + str(exc))[:24]}"},
                    )
                except Exception:
                    pass

    async def _consume(self) -> None:
        while True:
            self.store.recover_retryable_messages()
            for path in self.store.pending_messages():
                message = self.store.load_message(path)
                attachments = []
                try:
                    if _needs_message_detail(message):
                        try:
                            detail = await self.channel.fetch_message(
                                message.message_id
                            )
                        except Exception as exc:
                            raise FeishuRetryableError(
                                f"消息详情获取失败，请确认 im:message:readonly 权限: {exc}"
                            ) from exc
                        message = enrich_from_message_detail(message, detail)
                    resource_failures = []
                    if message.content_type in SUPPORTED_MESSAGE_TYPES:
                        for resource in message.resources:
                            if resource.type != "image":
                                continue
                            try:
                                dest = self.store.media / _digest(message.message_id)
                                downloaded = await self.channel.download_resource_to_file(
                                    resource.file_key,
                                    resource_type="image",
                                    message_id=message.message_id,
                                    dest_dir=dest,
                                    file_name=resource.file_name or None,
                                )
                                attachments.append(
                                    _ensure_image_suffix(Path(downloaded))
                                )
                            except Exception as exc:
                                resource_failures.append(
                                    f"{resource.file_key}: {exc}"
                                )
                    if (
                        resource_failures
                        and not attachments
                        and not message.text
                        and not extract_urls_from_message(message)
                    ):
                        raise FeishuRetryableError(
                            "图片下载失败: " + "; ".join(resource_failures)
                        )
                    result = self.store.accept(
                        message,
                        attachments,
                        self.bind_only,
                        resource_failures,
                    )
                    if result.reply:
                        try:
                            await self._reply(message, result.reply)
                        except Exception:
                            pass
                    for capture_id in result.capture_ids:
                        try:
                            await self._send_mode_card(message, capture_id)
                        except Exception as exc:
                            found = self.store.capture(capture_id)
                            if found is not None:
                                capture_path, capture = found
                                capture["mode_card_error"] = str(exc)
                                _write_json(capture_path, capture)
                    self.store.finish_message(path)
                    if result.bound:
                        self.bound.set()
                except FeishuRetryableError as exc:
                    retry_count = int(
                        json.loads(path.read_text(encoding="utf-8")).get(
                            "retry_count",
                            0,
                        )
                    )
                    if retry_count == 0:
                        try:
                            await self._reply(
                                message,
                                f"本条收件暂未完成，将自动重试：{exc}",
                            )
                        except Exception:
                            pass
                    self.store.retry_message(path, str(exc))
                except Exception as exc:
                    try:
                        await self._reply(message, f"本条收件失败：{exc}")
                    except Exception:
                        pass
                    self.store.fail_message(path, str(exc))
            await asyncio.sleep(0.2)

    async def _send_mode_card(
        self,
        message: FeishuInbound,
        capture_id: str,
    ) -> None:
        found = self.store.capture(capture_id)
        if found is None:
            return
        _, capture = found
        existing = str(capture.get("mode_card_message_id") or "")
        card = build_mode_card(capture)
        if existing:
            await self._update_mode_card(existing, capture)
            return
        sent = await self.channel.send(
            message.chat_id,
            card,
            {
                "reply_to": message.message_id,
                "uuid": f"mode-card-{_digest(capture_id)[:24]}",
            },
        )
        if not getattr(sent, "success", True) or not getattr(sent, "message_id", ""):
            raise RuntimeError("飞书模式选择卡片发送失败")
        if not self.store.record_mode_card(capture_id, str(sent.message_id)):
            raise RuntimeError("飞书模式卡片映射保存失败")

    async def _update_mode_card(
        self,
        card_message_id: str,
        capture: dict[str, Any],
    ) -> None:
        card = build_mode_card(capture)
        payload = getattr(card, "data", card)
        sent = await self.channel.update_card(card_message_id, payload)
        if not getattr(sent, "success", True):
            raise RuntimeError("飞书模式选择卡片更新失败")

    async def _notify(self) -> None:
        while True:
            for path, report in self.store.pending_notifications():
                lines = [
                    f"批次 {report['bundle_id']} 处理完成：状态 {report['status']}。",
                    f"资料 {report['capture_count']} 条，生成笔记 {len(report.get('note_titles', []))} 篇。",
                ]
                lines.extend(f"- {title}" for title in report.get("note_titles", [])[:10])
                if report.get("errors"):
                    lines.append("失败摘要：")
                    lines.extend(f"- {item}" for item in report["errors"][:5])
                try:
                    sent = await self.channel.send(
                        report["chat_id"],
                        {"text": "\n".join(lines)},
                        {"uuid": f"notify-{report['bundle_id']}"},
                    )
                    if getattr(sent, "success", True):
                        self.store.mark_notified(path, report)
                except Exception:
                    pass
            await asyncio.sleep(self.config.chatbot.process_interval_seconds)

    async def _reply(self, message: FeishuInbound, text: str) -> None:
        sent = await self.channel.send(
            message.chat_id,
            {"text": text},
            {
                "reply_to": message.message_id,
                "uuid": f"reply-{_digest(message.message_id + text)[:32]}",
            },
        )
        if not getattr(sent, "success", True):
            raise RuntimeError("飞书回复发送失败")


def load_feishu_credentials(config: FeishuConfig) -> tuple[str, str]:
    app_id = os.environ.get(config.app_id_env, "")
    app_secret = os.environ.get(config.app_secret_env, "")
    if app_id and app_secret:
        return app_id, app_secret
    path = config.credentials_file
    if not path.is_file():
        raise RuntimeError(
            f"缺少飞书凭证环境变量 {config.app_id_env}/{config.app_secret_env}"
        )
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode != 0o600:
        raise RuntimeError(f"飞书凭证文件权限必须为 0600: {path}")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    app_id = values.get(config.app_id_env, "")
    app_secret = values.get(config.app_secret_env, "")
    if not app_id or not app_secret:
        raise RuntimeError("飞书凭证文件缺少 app_id 或 app_secret")
    return app_id, app_secret


def extract_urls(text: str) -> list[str]:
    result = []
    for match in URL_PATTERN.findall(text):
        value = match.rstrip(".,;:!?，。；：！？")
        if value not in result:
            result.append(value)
    return result


def extract_urls_from_message(message: FeishuInbound) -> list[str]:
    values = extract_urls(message.text)

    def visit(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                visit(child, str(child_key).lower())
        elif isinstance(value, list):
            for child in value:
                visit(child, key)
        elif isinstance(value, str) and key in {
            "content",
            "href",
            "link",
            "origin_url",
            "share_url",
            "text",
            "url",
        }:
            for url in extract_urls(value):
                if url not in values:
                    values.append(url)

    visit(message.raw_message)
    return values


def enrich_from_message_detail(
    message: FeishuInbound,
    response: dict[str, Any],
) -> FeishuInbound:
    data = response.get("data", response)
    items = data.get("items", []) if isinstance(data, dict) else []
    item = items[0] if isinstance(items, list) and items else data
    if not isinstance(item, dict):
        return message
    body = item.get("body", {})
    content = body.get("content", "") if isinstance(body, dict) else ""
    parsed: Any = content
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            parsed = content

    text_parts = []
    resources = list(message.resources)

    def visit(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                visit(child, str(child_key).lower())
        elif isinstance(value, list):
            for child in value:
                visit(child, key)
        elif isinstance(value, str):
            if key in {"text", "title", "content", "url", "href", "link"}:
                stripped = value.strip()
                if stripped and stripped not in text_parts:
                    text_parts.append(stripped)
            if key in {"image_key", "img_key"} and value:
                candidate = FeishuResource("image", value, "")
                if candidate not in resources:
                    resources.append(candidate)

    visit(parsed)
    detail_text = "\n".join(text_parts).strip()
    raw_message = {
        "event": message.raw_message,
        "detail": item,
    }
    return replace(
        message,
        content_type=str(item.get("msg_type") or message.content_type),
        text=message.text or detail_text,
        resources=tuple(resources),
        raw_message=raw_message,
    )


def _needs_message_detail(message: FeishuInbound) -> bool:
    if message.content_type == "image":
        return not message.resources
    if message.text or extract_urls_from_message(message):
        return False
    return message.content_type in {
        "interactive",
        "post",
        "share_chat",
        "share_user",
        "text",
        "url",
    }


def build_mode_card(capture: dict[str, Any]) -> Any:
    try:
        from lark_oapi.channel.card.builder import new_card
    except ImportError as exc:
        raise RuntimeError("缺少 lark-oapi，无法构建模式选择卡片") from exc

    selected = str(capture.get("mode") or "")
    preview = str(capture.get("text") or "").replace("\n", " ").strip()
    if not preview:
        attachments = capture.get("attachments", [])
        urls = capture.get("urls", [])
        preview = (
            f"{len(attachments)} 张图片"
            if attachments
            else (str(urls[0]) if urls else "资料")
        )
    preview = preview[:120]
    status = f"已选择：{MODES[selected]}" if selected in MODES else "请选择处理模式"
    action_base = {
        "action": "select_mode",
        "capture_id": str(capture.get("capture_id") or ""),
        "bundle_id": str(capture.get("bundle_id") or ""),
    }

    def option(mode: str) -> dict[str, Any]:
        return {
            "label": MODES[mode],
            "action": {**action_base, "mode": mode},
            "style": "primary" if selected == mode else "default",
        }

    return (
        new_card()
        .header("选择资料处理模式", subtitle=status, template="blue")
        .markdown(f"**资料预览**\n{preview}")
        .buttons([option("summary"), option("explain")])
        .buttons([option("supplement"), option("merge_summary")])
        .footer("发送 #完成 前可以重新选择")
        .build()
    )


def refresh_batch_reports(
    queue: QueueStore,
    notes: list[Any],
    errors: list[str],
) -> None:
    root = queue.root / "chatbot" / "feishu"
    batches = root / "batches"
    if not batches.is_dir():
        return
    note_titles: dict[str, list[str]] = {}
    for note in notes:
        for task_id in getattr(note, "capture_ids", []):
            note_titles.setdefault(task_id, []).append(str(note.title))
    for path in batches.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        previous_status = str(data.get("status") or "")
        if previous_status == "complete":
            continue
        task_ids = [str(item) for item in data.get("task_ids", [])]
        if not task_ids:
            data["status"] = "complete"
            _write_json(path, data)
            continue
        done = {
            item
            for item in task_ids
            if (queue.done / f"{item}.json").exists()
        }
        failed = {
            item
            for item in task_ids
            if (queue.failed / f"{item}.json").exists()
        }
        processing = {
            item
            for item in task_ids
            if (queue.processing / f"{item}.json").exists()
        }
        retryable = {
            item
            for item in task_ids
            if (queue.retryable / f"{item}.json").exists()
        }
        titles = [str(item) for item in data.get("note_titles", [])]
        for task_id in task_ids:
            for title in note_titles.get(task_id, []):
                if title not in titles:
                    titles.append(title)
        if done and not titles:
            titles.extend(_discover_mweb_note_titles(queue.mweb_root, done))
        data["note_titles"] = titles
        batch_errors = [str(item) for item in data.get("errors", [])]
        batch_errors = [
            error
            for error in batch_errors
            if not (
                any(error.startswith(f"{task_id}:") for task_id in done)
                and any(
                    marker in error.lower()
                    for marker in (
                        "ollama request failed",
                        "connection refused",
                        "lm studio",
                        "deepseek",
                        "模型请求失败",
                    )
                )
            )
        ]
        for error in errors:
            if any(error.startswith(f"{task_id}:") for task_id in task_ids):
                if error not in batch_errors:
                    batch_errors.append(error)
        data["errors"] = batch_errors
        if len(done | failed) != len(task_ids):
            data["status"] = (
                "retryable"
                if retryable
                else ("processing" if processing or done or failed else "queued")
            )
            _write_json(path, data)
            continue
        import_failed = int(data.get("import_failed", 0))
        data["status"] = (
            "partial"
            if done and (failed or import_failed or data.get("errors"))
            else ("failed" if failed or import_failed else "complete")
        )
        data["completed_at"] = datetime.now().astimezone().isoformat()
        if data["status"] != previous_status and data.get("notified"):
            data["notified"] = False
            data.pop("notified_at", None)
        _write_json(path, data)


def _discover_mweb_note_titles(root: Path, task_ids: set[str]) -> list[str]:
    titles = []
    if not root.is_dir():
        return titles
    for path in root.rglob("*.md"):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        capture_ids = re.search(r"^capture_ids:\s*\[(.*)\]$", text, re.MULTILINE)
        if not capture_ids or not any(
            task_id in capture_ids.group(1) for task_id in task_ids
        ):
            continue
        match = re.search(r"^title:\s*(.+)$", text, re.MULTILINE)
        if not match:
            continue
        raw = match.group(1).strip()
        try:
            title = str(json.loads(raw))
        except json.JSONDecodeError:
            title = raw.strip("\"'")
        if title and title not in titles:
            titles.append(title)
    return titles


def load_manifest_captures(path: Path) -> list[dict[str, Any]]:
    from .wechat import load_manifest

    return load_manifest(path)["captures"]


def existing_task_ids(
    queue: QueueStore,
    captures: list[dict[str, Any]],
) -> list[str]:
    result = []
    folders = [
        queue.pending,
        queue.processing,
        queue.done,
        queue.failed,
        queue.retryable,
    ]
    for capture in captures:
        task_id = f"FS-{capture['fingerprint'][:20]}"
        if any((folder / f"{task_id}.json").exists() for folder in folders):
            result.append(task_id)
    return result


def _import_errors(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        f"导入失败: {item.get('error', '')}"
        for item in data.get("failures", [])
    ]


def _source_type(has_text: bool, has_url: bool, has_attachments: bool) -> str:
    if int(has_text) + int(has_url) + int(has_attachments) > 1:
        return "mixed"
    if has_attachments:
        return "image"
    if has_url:
        return "url"
    return "text"


def _ensure_image_suffix(path: Path) -> Path:
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return path
    from PIL import Image

    with Image.open(path) as image:
        suffix = {
            "GIF": ".gif",
            "HEIF": ".heic",
            "JPEG": ".jpg",
            "PNG": ".png",
            "WEBP": ".webp",
        }.get(image.format or "")
    if not suffix:
        raise ValueError(f"飞书资源不是支持的图片: {path.name}")
    target = path.with_suffix(suffix)
    path.replace(target)
    return target


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
