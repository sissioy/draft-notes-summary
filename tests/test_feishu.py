import asyncio
import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from link_notes.browser_use import BrowserResult
from link_notes.config import FeishuConfig, load_config
from link_notes.feishu import (
    FeishuBot,
    FeishuBundleStore,
    FeishuInbound,
    FeishuResource,
    build_mode_card,
    enrich_from_message_detail,
    extract_urls,
    load_feishu_credentials,
    refresh_batch_reports,
)
from link_notes.launchd import LaunchdManager
from link_notes.markdown import MWebWriter, WrittenNote
from link_notes.ollama import NoteDraft
from link_notes.processor import Processor
from link_notes.queue import QueueStore
from link_notes.task import Task
from link_notes.topics import TopicPipeline
from link_notes.wechat import ManifestImporter, load_manifest


def inbound(
    message_id,
    text="",
    content_type="text",
    resources=(),
    sender_id="ou-user",
    chat_id="oc-chat",
    chat_type="p2p",
):
    return FeishuInbound(
        event_id=f"event-{message_id}",
        message_id=message_id,
        created_at="2026-07-28T12:00:00+08:00",
        chat_id=chat_id,
        chat_type=chat_type,
        sender_id=sender_id,
        content_type=content_type,
        text=text,
        resources=resources,
    )


def select_mode(store, result, mode="summary"):
    capture_id = result.capture_ids[0]
    found = store.capture(capture_id)
    assert found is not None
    _, capture = found
    card_message_id = f"card-{capture_id}"
    assert store.record_mode_card(capture_id, card_message_id)
    return store.select_mode(
        capture_id,
        mode,
        "ou-user",
        "oc-chat",
        card_message_id,
        capture["bundle_id"],
    )


class FeishuTests(unittest.TestCase):
    def test_card_action_callback_updates_selected_mode(self):
        class Channel:
            def __init__(self):
                self.updated = []

            async def update_card(self, message_id, card):
                self.updated.append((message_id, card))
                return SimpleNamespace(success=True)

            async def send(self, to, message, opts=None):
                return SimpleNamespace(success=True, message_id="reply")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FeishuBundleStore(
                QueueStore(root / "queue", root / "mweb")
            )
            store.bind("ou-user", "oc-chat")
            received = store.accept(inbound("om-action", "资料"), [])
            capture_id = received.capture_ids[0]
            _, capture = store.capture(capture_id)
            store.record_mode_card(capture_id, "om-card")
            channel = Channel()
            bot = FeishuBot.__new__(FeishuBot)
            bot.store = store
            bot.channel = channel
            event = SimpleNamespace(
                message_id="om-card",
                chat_id="oc-chat",
                operator=SimpleNamespace(open_id="ou-user"),
                action=SimpleNamespace(
                    value={
                        "action": "select_mode",
                        "capture_id": capture_id,
                        "bundle_id": capture["bundle_id"],
                        "mode": "explain",
                    }
                ),
            )
            asyncio.run(bot._on_card_action(event))
            _, selected = store.capture(capture_id)
            self.assertEqual(selected["mode"], "explain")
            self.assertEqual(channel.updated[0][0], "om-card")

    def test_merge_summary_messages_generate_one_note(self):
        class FakeModel:
            def generate_json(self, prompt, mode="summary"):
                if "知识资料切分器" in prompt:
                    return {
                        "topics": [
                            {
                                "title": "主题",
                                "summary": "摘要",
                                "keywords": [],
                                "evidence": "资料",
                            }
                        ]
                    }
                return {
                    "title": "合并总结",
                    "category": "未分类",
                    "tags": [],
                    "body": "两条资料的合并正文",
                }

            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = QueueStore(root / "queue", root / "mweb", ["未分类"])
            store = FeishuBundleStore(queue)
            store.bind("ou-user", "oc-chat")
            first = store.accept(inbound("om-merge-1", "脑科学资料"), [])
            second = store.accept(inbound("om-merge-2", "云服务资料"), [])
            select_mode(store, first, "merge_summary")
            select_mode(store, second, "merge_summary")
            store.accept(inbound("om-merge-done", "#完成"), [])

            model = FakeModel()
            processor = Processor.__new__(Processor)
            processor.config = SimpleNamespace(
                processing=SimpleNamespace(
                    page_screenshot_vision=False,
                    max_page_screenshots=0,
                )
            )
            processor.queue = queue
            processor.ollama = model
            processor.writer = MWebWriter(root / "mweb", ["未分类"])
            processor.pipeline = TopicPipeline(model, ["未分类"], 3, 0.78)
            processor.telegram = SimpleNamespace(send=lambda message: None)

            result = processor.process_once()
            self.assertEqual((result.processed, result.failed), (2, 0))
            self.assertEqual(len(result.notes), 1)
            self.assertEqual(len(result.notes[0].capture_ids), 2)
            text = result.notes[0].path.read_text(encoding="utf-8")
            self.assertIn("mode: merge_summary", text)
            self.assertIn("mode_name: 合并总结", text)

    def test_mode_card_selection_is_persistent_mutable_and_authorized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FeishuBundleStore(
                QueueStore(root / "queue", root / "mweb")
            )
            store.bind("ou-user", "oc-chat")
            received = store.accept(inbound("om-mode", "资料"), [])
            capture_id = received.capture_ids[0]
            _, capture = store.capture(capture_id)
            card_id = "om-card"
            self.assertTrue(store.record_mode_card(capture_id, card_id))

            selected = store.select_mode(
                capture_id,
                "summary",
                "ou-user",
                "oc-chat",
                card_id,
                capture["bundle_id"],
            )
            selected_at = selected["mode_selected_at"]
            repeated = store.select_mode(
                capture_id,
                "summary",
                "ou-user",
                "oc-chat",
                card_id,
                capture["bundle_id"],
            )
            self.assertEqual(repeated["mode_selected_at"], selected_at)
            changed = store.select_mode(
                capture_id,
                "merge_summary",
                "ou-user",
                "oc-chat",
                card_id,
                capture["bundle_id"],
            )
            self.assertEqual(changed["mode"], "merge_summary")
            with self.assertRaises(PermissionError):
                store.select_mode(
                    capture_id,
                    "summary",
                    "ou-other",
                    "oc-chat",
                    card_id,
                    capture["bundle_id"],
                )

            reloaded = FeishuBundleStore(
                QueueStore(root / "queue", root / "mweb")
            )
            _, persisted = reloaded.capture(capture_id)
            self.assertEqual(persisted["mode"], "merge_summary")
            self.assertEqual(persisted["mode_card_message_id"], card_id)

    def test_mode_card_contains_four_capture_bound_actions(self):
        capture = {
            "capture_id": "FSC-one",
            "bundle_id": "FSB-one",
            "text": "测试资料",
            "mode": "explain",
            "urls": [],
            "attachments": [],
        }
        card = build_mode_card(capture).data
        actions = []
        for element in card["body"]["elements"]:
            for column in element.get("columns", []):
                actions.extend(
                    item["value"]
                    for item in column.get("elements", [])
                    if item.get("tag") == "button"
                )
        self.assertEqual(
            {item["mode"] for item in actions},
            {"summary", "explain", "supplement", "merge_summary"},
        )
        self.assertTrue(
            all(item["capture_id"] == "FSC-one" for item in actions)
        )

    def test_message_detail_recovers_link_and_image_key(self):
        message = inbound(
            "om-detail",
            "",
            "interactive",
        )
        enriched = enrich_from_message_detail(
            message,
            {
                "data": {
                    "items": [
                        {
                            "msg_type": "post",
                            "body": {
                                "content": json.dumps(
                                    {
                                        "title": "分享标题",
                                        "url": "https://example.com/article",
                                        "image_key": "img-key",
                                    }
                                )
                            },
                        }
                    ]
                }
            },
        )
        self.assertIn("https://example.com/article", enriched.text)
        self.assertEqual(enriched.resources[0].file_key, "img-key")

    def test_retryable_message_recovers_with_original_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FeishuBundleStore(
                QueueStore(root / "queue", root / "mweb")
            )
            store.init_dirs()
            message = inbound("om-retry", "", "image")
            self.assertTrue(store.stage(message))
            path = store.pending_messages()[0]
            store.retry_message(path, "download failed")
            failure = next(store.message_failures.glob("*.json"))
            data = json.loads(failure.read_text(encoding="utf-8"))
            data["next_retry_at"] = "2000-01-01T00:00:00+00:00"
            failure.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(store.recover_retryable_messages(), 1)
            self.assertEqual(store.load_message(store.pending_messages()[0]).message_id, "om-retry")

    def test_real_channel_is_created_before_asyncio_runner_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.toml"
            config_path.write_text(
                "\n".join(
                    [
                        "[paths]",
                        f'queue_root = "{root / "queue"}"',
                        f'mweb_root = "{root / "mweb"}"',
                        "[chatbot.feishu]",
                        "enabled = true",
                        'app_id_env = "TEST_CHANNEL_APP_ID"',
                        'app_secret_env = "TEST_CHANNEL_APP_SECRET"',
                    ]
                ),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "TEST_CHANNEL_APP_ID": "cli_test",
                    "TEST_CHANNEL_APP_SECRET": "secret",
                },
            ):
                bot = FeishuBot(load_config(str(config_path)))
            from lark_oapi.ws import client as ws_client

            self.assertIsNotNone(bot.channel)
            self.assertFalse(ws_client.loop.is_running())

    def test_bot_handler_only_persists_bound_private_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FeishuBundleStore(QueueStore(root / "queue", root / "mweb"))
            store.init_dirs()
            store.bind("ou-user", "oc-chat")
            bot = FeishuBot.__new__(FeishuBot)
            bot.store = store
            bot.bind_only = False

            def sdk(message_id, sender_id):
                return SimpleNamespace(
                    id=message_id,
                    message_id=message_id,
                    create_time=1785200000000,
                    chat_id="oc-chat",
                    chat_type="p2p",
                    sender_id=sender_id,
                    raw_content_type="text",
                    content_text="资料",
                    resources=[],
                    raw={"header": {"event_id": f"event-{message_id}"}},
                )

            asyncio.run(bot._on_message(sdk("allowed", "ou-user")))
            asyncio.run(bot._on_message(sdk("denied", "ou-other")))
            self.assertEqual(len(store.pending_messages()), 1)
            self.assertEqual(store.load_message(store.pending_messages()[0]).message_id, "allowed")

    def test_simulated_bundle_runs_end_to_end_into_mweb(self):
        class FakeOllama:
            def generate_json(self, prompt):
                if "知识整理路由器" in prompt:
                    return {
                        "mode": "summary",
                        "reason": "一般资料",
                        "verification_needed": False,
                    }
                if "知识资料切分器" in prompt:
                    return {
                        "topics": [
                            {
                                "title": "批次主题",
                                "summary": "摘要",
                                "keywords": ["批次"],
                                "evidence": "飞书资料",
                            }
                        ]
                    }
                if "同一主题的资料" in prompt:
                    return {
                        "title": "飞书批次笔记",
                        "category": "未分类",
                        "tags": ["飞书"],
                        "body": "整理后的正文",
                    }
                return {"merge": False}

            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

            def describe_image(self, path, prompt):
                return "图片内容"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = QueueStore(root / "queue", root / "mweb", ["未分类"])
            store = FeishuBundleStore(queue)
            store.bind("ou-user", "oc-chat")
            received = store.accept(inbound("om-e2e", "需要整理的资料"), [])
            select_mode(store, received)
            sealed = store.accept(inbound("om-finish", "#完成"), [])

            ollama = FakeOllama()
            processor = Processor.__new__(Processor)
            processor.config = SimpleNamespace(
                processing=SimpleNamespace(
                    page_screenshot_vision=False,
                    max_page_screenshots=0,
                )
            )
            processor.queue = queue
            processor.ollama = ollama
            processor.writer = MWebWriter(root / "mweb", ["未分类"])
            processor.pipeline = TopicPipeline(ollama, ["未分类"], 3, 0.78)
            processor.telegram = SimpleNamespace(send=lambda message: None)

            result = processor.process_once()

            self.assertEqual((result.processed, result.failed), (1, 0))
            note_text = result.notes[0].path.read_text(encoding="utf-8")
            self.assertIn('source: "feishu"', note_text)
            self.assertIn(f'bundle_id: "{sealed.bundle_id}"', note_text)
            report = json.loads(
                (store.batches / f"{sealed.bundle_id}.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["note_titles"], ["飞书批次笔记"])

    def test_processor_extracts_every_url_in_one_message(self):
        class Browser:
            def __init__(self):
                self.urls = []

            def extract(self, url, task_id):
                self.urls.append(url)
                return BrowserResult(
                    title=url,
                    final_url=f"{url}/final",
                    visible_text=f"{url} 正文",
                    screenshots=[],
                    assets=[],
                    comments=[],
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_path = root / "task.json"
            task_path.write_text(
                json.dumps(
                    {
                        "id": "FS-links",
                        "created_at": "2026-07-28T12:00:00+08:00",
                        "mode": "auto",
                        "source_type": "url",
                        "url": "https://example.com/a",
                        "urls": [
                            "https://example.com/a",
                            "https://example.com/b",
                        ],
                        "text": "",
                        "attachments": [],
                        "status": "processing",
                    }
                ),
                encoding="utf-8",
            )
            processor = Processor.__new__(Processor)
            processor.config = SimpleNamespace(
                processing=SimpleNamespace(
                    page_screenshot_vision=False,
                    max_page_screenshots=0,
                )
            )
            processor.browser = Browser()
            processor.queue = QueueStore(root / "queue", root / "mweb")
            processor.ollama = SimpleNamespace(
                describe_image=lambda path, prompt: "图片"
            )

            material, sources, assets = processor.collect_material_bundle(
                Task.from_path(task_path)
            )

            self.assertEqual(
                processor.browser.urls,
                ["https://example.com/a", "https://example.com/b"],
            )
            self.assertEqual(
                sources,
                [
                    "https://example.com/a/final",
                    "https://example.com/b/final",
                ],
            )
            self.assertIn("下一条链接", material)
            self.assertEqual(assets, [])

    def test_sdk_message_normalization_and_persistent_event_dedup(self):
        resource = SimpleNamespace(type="image", file_key="img-key", file_name="a.jpg")
        sdk_message = SimpleNamespace(
            id="om-1",
            message_id="om-1",
            create_time=1785200000000,
            chat_id="oc-chat",
            chat_type="p2p",
            sender_id="ou-user",
            raw_content_type="post",
            content_text="正文 https://example.com/a",
            resources=[resource],
            raw={"header": {"event_id": "evt-1"}},
        )
        normalized = FeishuInbound.from_sdk_message(sdk_message)
        self.assertEqual(normalized.event_id, "evt-1")
        self.assertEqual(normalized.resources[0].file_key, "img-key")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FeishuBundleStore(QueueStore(root / "queue", root / "mweb"))
            self.assertTrue(store.stage(normalized))
            self.assertFalse(store.stage(normalized))
            self.assertEqual(len(store.pending_messages()), 1)
            self.assertFalse(store.stage(inbound("group", chat_type="group")))

    def test_bundle_commands_multi_links_images_and_v2_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = QueueStore(root / "queue", root / "mweb", ["未分类"])
            store = FeishuBundleStore(queue, max_messages=100)
            self.assertTrue(store.bind("ou-user", "oc-chat"))
            first = store.accept(
                inbound(
                    "om-1",
                    "资料 https://example.com/a 以及 https://example.com/b",
                    "post",
                ),
                [],
            )
            self.assertIn("1 条", first.reply)
            select_mode(store, first, "summary")
            image = root / "image.jpg"
            image.write_bytes(b"image")
            second = store.accept(
                inbound(
                    "om-2",
                    "",
                    "image",
                    (FeishuResource("image", "key", "image.jpg"),),
                ),
                [image],
            )
            self.assertIn("2 条", second.reply)
            select_mode(store, second, "explain")
            literal = store.accept(inbound("om-3", "正文中出现 #完成"), [])
            self.assertIn("3 条", literal.reply)
            blocked = store.accept(inbound("om-blocked", "#完成"), [])
            self.assertIn("1 条资料未选择", blocked.reply)
            select_mode(store, literal, "merge_summary")
            status = store.accept(inbound("om-4", "#状态"), []).reply
            self.assertIn("当前批次 3 条", status)
            self.assertIn("已选择 3 条", status)

            sealed = store.accept(inbound("om-5", "#完成"), [])
            self.assertTrue(sealed.bundle_id)
            report = json.loads(
                (store.batches / f"{sealed.bundle_id}.json").read_text(encoding="utf-8")
            )
            self.assertEqual(report["capture_count"], 3)
            self.assertEqual(len(report["task_ids"]), 3)
            manifest_path = store.sealed / sealed.bundle_id / "manifest.json"
            manifest = load_manifest(manifest_path)
            self.assertEqual(manifest["schema_version"], 2)
            self.assertEqual(manifest["source"], "feishu")
            self.assertEqual(
                manifest["captures"][0]["urls"],
                ["https://example.com/a", "https://example.com/b"],
            )
            self.assertEqual(manifest["captures"][0]["mode"], "summary")
            self.assertTrue(manifest["captures"][0]["mode_selected_at"])

            tasks = [Task.from_path(path) for path in queue.pending.glob("*.json")]
            link_task = next(task for task in tasks if task.source_message_id == "om-1")
            self.assertEqual(link_task.source, "feishu")
            self.assertEqual(link_task.bundle_id, sealed.bundle_id)
            self.assertEqual(len(link_task.urls or []), 2)
            self.assertEqual(link_task.mode, "summary")
            duplicate = ManifestImporter(queue, "feishu", store.root).import_manifest(
                manifest_path
            )
            self.assertEqual(duplicate.imported, 0)
            self.assertEqual(duplicate.duplicates, 3)
            self.assertIn("批次为空", store.accept(inbound("om-6", "#完成"), []).reply)

    def test_cancel_limit_unsupported_and_authorization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = FeishuBundleStore(
                QueueStore(root / "queue", root / "mweb"),
                max_messages=1,
            )
            store.bind("ou-user", "oc-chat")
            self.assertEqual(
                store.accept(inbound("other", "资料", sender_id="ou-other"), []).reply,
                "",
            )
            self.assertIn("暂不支持", store.accept(inbound("file", "", "file"), []).reply)
            store.accept(inbound("one", "一条"), [])
            self.assertIn("上限", store.accept(inbound("two", "二条"), []).reply)
            self.assertIn("1 条", store.accept(inbound("cancel", "#取消"), []).reply)
            self.assertIn("没有待取消", store.accept(inbound("cancel2", "#取消"), []).reply)

    def test_url_extraction_deduplicates_and_trims_punctuation(self):
        self.assertEqual(
            extract_urls(
                "https://example.com/a，重复 https://example.com/a 另一个 https://x.test/b。"
            ),
            ["https://example.com/a", "https://x.test/b"],
        )

    def test_credentials_require_environment_or_mode_0600_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feishu.env"
            path.write_text(
                "TEST_FS_ID=cli_test\nTEST_FS_SECRET=secret\n",
                encoding="utf-8",
            )
            config = FeishuConfig(
                enabled=True,
                app_id_env="TEST_FS_ID",
                app_secret_env="TEST_FS_SECRET",
                credentials_file=path,
            )
            with patch.dict(os.environ, {}, clear=True):
                path.chmod(0o644)
                with self.assertRaisesRegex(RuntimeError, "0600"):
                    load_feishu_credentials(config)
                path.chmod(0o600)
                self.assertEqual(
                    load_feishu_credentials(config),
                    ("cli_test", "secret"),
                )
                with patch.dict(
                    os.environ,
                    {"TEST_FS_ID": "env-id", "TEST_FS_SECRET": "env-secret"},
                ):
                    self.assertEqual(
                        load_feishu_credentials(config),
                        ("env-id", "env-secret"),
                    )

    def test_batch_report_and_mweb_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = QueueStore(root / "queue", root / "mweb", ["未分类"])
            queue.init_dirs()
            batch_root = queue.root / "chatbot" / "feishu" / "batches"
            batch_root.mkdir(parents=True)
            report_path = batch_root / "bundle.json"
            report_path.write_text(
                json.dumps(
                    {
                        "bundle_id": "bundle",
                        "task_ids": ["FS-one", "FS-two"],
                        "status": "queued",
                        "notified": False,
                    }
                ),
                encoding="utf-8",
            )
            (queue.done / "FS-one.json").write_text("{}", encoding="utf-8")
            (queue.failed / "FS-two.json").write_text("{}", encoding="utf-8")
            note = WrittenNote(
                root / "note.md",
                "未分类",
                "测试笔记",
                ["FS-one"],
            )
            refresh_batch_reports(queue, [note], ["FS-two: 失败原因"])
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["note_titles"], ["测试笔记"])
            self.assertEqual(report["errors"], ["FS-two: 失败原因"])

            task_path = root / "task.json"
            task_path.write_text(
                json.dumps(
                    {
                        "id": "FS-one",
                        "created_at": "2026-07-28T12:00:00+08:00",
                        "mode": "summary",
                        "source_type": "text",
                        "url": "",
                        "text": "资料",
                        "attachments": [],
                        "status": "processing",
                        "source": "feishu",
                        "bundle_id": "bundle",
                        "source_message_id": "om-1",
                    }
                ),
                encoding="utf-8",
            )
            written = MWebWriter(root / "mweb", ["未分类"]).write(
                Task.from_path(task_path),
                NoteDraft("标题", "未分类", ["标签"], "正文"),
                "",
                [],
            )
            text = written.path.read_text(encoding="utf-8")
            self.assertIn('source: "feishu"', text)
            self.assertIn('bundle_id: "bundle"', text)
            self.assertIn('source_message_ids: ["om-1"]', text)

    def test_recovered_failed_batch_refreshes_and_notifies_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = QueueStore(root / "queue", root / "mweb", ["未分类"])
            queue.init_dirs()
            batch_root = queue.root / "chatbot" / "feishu" / "batches"
            batch_root.mkdir(parents=True)
            report_path = batch_root / "bundle.json"
            report_path.write_text(
                json.dumps(
                    {
                        "bundle_id": "bundle",
                        "capture_count": 1,
                        "task_ids": ["FS-one"],
                        "status": "failed",
                        "note_titles": [],
                        "errors": [
                            "FS-one: ollama request failed: connection refused"
                        ],
                        "notified": True,
                        "notified_at": "2026-07-28T12:00:00+08:00",
                    }
                ),
                encoding="utf-8",
            )
            (queue.done / "FS-one.json").write_text("{}", encoding="utf-8")
            note_path = queue.mweb_root / "未分类" / "恢复后的笔记.md"
            note_path.parent.mkdir(parents=True, exist_ok=True)
            note_path.write_text(
                "\n".join(
                    [
                        "---",
                        'title: "恢复后的笔记"',
                        'capture_ids: ["FS-one"]',
                        "---",
                        "",
                        "正文",
                    ]
                ),
                encoding="utf-8",
            )

            refresh_batch_reports(queue, [], [])

            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["note_titles"], ["恢复后的笔记"])
            self.assertEqual(report["errors"], [])
            self.assertFalse(report["notified"])
            self.assertNotIn("notified_at", report)

    def test_launchd_install_contains_two_jobs_and_no_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.toml"
            config_path.write_text(
                "\n".join(
                    [
                        "[paths]",
                        f'queue_root = "{root / "queue"}"',
                        f'mweb_root = "{root / "mweb"}"',
                        "[chatbot]",
                        "process_interval_seconds = 7",
                        "[chatbot.feishu]",
                        "enabled = true",
                    ]
                ),
                encoding="utf-8",
            )
            manager = LaunchdManager(
                load_config(str(config_path)),
                config_path,
                home=root / "home",
            )
            paths = manager.install()
            self.assertEqual(len(paths), 2)
            payloads = []
            for path in paths:
                with path.open("rb") as source:
                    payloads.append(plistlib.load(source))
                self.assertNotIn("FEISHU_APP_SECRET", path.read_text(encoding="utf-8"))
            arguments = [item["ProgramArguments"] for item in payloads]
            self.assertTrue(any(["bot", "feishu", "run"] == item[-3:] for item in arguments))
            self.assertTrue(any("--interval" in item and "7" in item for item in arguments))


if __name__ == "__main__":
    unittest.main()
