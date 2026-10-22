import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from link_notes.browser_use import BrowserResult, comment_selectors, filter_valuable_comments
from link_notes.markdown import MWebWriter
from link_notes.ollama import NoteDraft
from link_notes.processor import Processor
from link_notes.queue import QueueStore
from link_notes.task import Task
from link_notes.topics import GeneratedNote, TopicPipeline
from link_notes.wechat import WechatImporter, load_manifest, write_normalized_manifest


class PipelineOllama:
    def generate_json(self, prompt):
        if "知识整理路由器" in prompt:
            return {"mode": "explain", "reason": "资料围绕概念关系", "verification_needed": False}
        if "知识资料切分器" in prompt:
            return {
                "topics": [
                    {
                        "title": "概念",
                        "summary": "概念摘要",
                        "keywords": ["概念"],
                        "evidence": "原始资料",
                    }
                ]
            }
        if "同一主题的资料" in prompt:
            return {"title": "概念说明", "category": "未分类", "tags": ["概念"], "body": "正文"}
        return {"merge": False}

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def describe_image(self, path, prompt):
        return "图片内容"


class ResultBrowser:
    def __init__(self, result):
        self.result = result

    def extract(self, url, task_id):
        return self.result


class WechatTests(unittest.TestCase):
    def test_manifest_import_is_idempotent_and_sequences_distinguish_repeats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "source.jpg"
            image.write_bytes(b"image")
            manifest = root / "manifest.json"
            normalized = root / "normalized.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "wechat-test",
                        "scan_mode": "history",
                        "history_complete": True,
                        "oldest_anchor": "old",
                        "newest_anchor": "new",
                        "captures": [
                            {
                                "created_at": "2026-07-18T12:00:00+08:00",
                                "type": "mixed",
                                "text": "相同内容",
                                "url": "",
                                "attachments": [str(image)],
                                "sequence": sequence,
                            }
                            for sequence in [0, 1]
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            data = write_normalized_manifest(manifest, normalized)
            self.assertNotEqual(data["captures"][0]["fingerprint"], data["captures"][1]["fingerprint"])

            queue = QueueStore(root / "queue", root / "mweb")
            importer = WechatImporter(queue)
            first = importer.import_manifest(normalized)
            second = importer.import_manifest(normalized)

            self.assertEqual((first.imported, first.duplicates, first.failed), (2, 0, 0))
            self.assertEqual((second.imported, second.duplicates, second.failed), (0, 2, 0))
            self.assertNotEqual(first.report_path, second.report_path)
            self.assertEqual(len(list(queue.pending.glob("*.json"))), 2)
            state = json.loads((queue.root / "wechat" / "state.json").read_text(encoding="utf-8"))
            self.assertTrue(state["history_complete"])
            self.assertEqual(state["oldest_anchor"], "old")
            self.assertEqual(Task.from_path(next(queue.pending.glob("*.json"))).mode, "auto")

    def test_manifest_rejects_missing_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "run_id": "wechat-missing",
                        "scan_mode": "incremental",
                        "captures": [
                            {
                                "created_at": "2026-07-18T12:00:00+08:00",
                                "type": "image",
                                "attachments": [str(Path(tmp) / "missing.jpg")],
                                "sequence": 0,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "does not exist"):
                load_manifest(manifest)

    def test_comment_filters_keep_informative_content(self):
        comments = [
            "哈哈哈哈",
            "加微信领取资料",
            "补充一个实际反例：这个方法在低温环境下会失效，因为材料参数发生变化。",
            "👍👍👍",
            "建议先记录三组数据，再比较结果，这样可以排除偶然误差。",
        ]
        selected = filter_valuable_comments(comments, "材料实验方法和数据", limit=10)
        self.assertEqual(len(selected), 2)
        self.assertTrue(any("反例" in item for item in selected))
        self.assertTrue(any("数据" in item for item in selected))
        self.assertIn(".js_comment_content", comment_selectors("https://mp.weixin.qq.com/s/a"))
        self.assertIn(".comment-item .content", comment_selectors("https://www.xiaohongshu.com/explore/a"))
        self.assertIn(".CommentItemV2 .RichText", comment_selectors("https://www.zhihu.com/question/1"))
        self.assertIn(".reply-item .reply-content", comment_selectors("https://www.bilibili.com/video/BV1"))

    def test_invalid_mode_decision_falls_back_to_summary(self):
        class InvalidOllama:
            def generate_json(self, prompt):
                return {"mode": "unknown"}

        pipeline = TopicPipeline(InvalidOllama(), ["未分类"], 3, 0.78)
        decision = pipeline.classify_mode("资料")
        self.assertEqual(decision.mode, "summary")
        self.assertFalse(decision.verification_needed)

    def test_mode_decision_accepts_all_supported_modes(self):
        class DecisionOllama:
            def __init__(self, mode):
                self.mode = mode

            def generate_json(self, prompt):
                return {
                    "mode": self.mode,
                    "reason": "测试",
                    "verification_needed": self.mode == "supplement",
                }

        for mode in ["summary", "explain", "supplement"]:
            with self.subTest(mode=mode):
                decision = TopicPipeline(DecisionOllama(mode), ["未分类"], 3, 0.78).classify_mode("资料")
                self.assertEqual(decision.mode, mode)
                self.assertEqual(decision.verification_needed, mode == "supplement")

    def test_auto_tasks_resolve_mode_group_and_write_mweb_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue = QueueStore(root / "queue", root / "mweb")
            queue.init_dirs()
            task_path = queue.processing / "WX-test.json"
            task_path.write_text(
                json.dumps(
                    {
                        "id": "WX-test",
                        "created_at": "2026-07-18T12:00:00+08:00",
                        "mode": "auto",
                        "source_type": "text",
                        "url": "",
                        "text": "请说明神经可塑性的机制",
                        "attachments": [],
                        "status": "processing",
                        "source": "wechat",
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ollama = PipelineOllama()
            processor = Processor.__new__(Processor)
            processor.queue = queue
            processor.writer = MWebWriter(root / "mweb")
            processor.ollama = ollama
            processor.pipeline = TopicPipeline(ollama, ["未分类"], 3, 0.78)

            result = processor.process_auto_tasks([Task.from_path(task_path)])

            self.assertEqual((result.processed, result.failed), (1, 0))
            self.assertEqual(len(result.notes), 1)
            note_text = result.notes[0].path.read_text(encoding="utf-8")
            self.assertIn("mode: explain", note_text)
            done = json.loads((queue.done / "WX-test.json").read_text(encoding="utf-8"))
            self.assertEqual(done["mode"], "explain")

    def test_grouped_note_writes_source_media_and_verification_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "source.jpg"
            image.write_bytes(b"image")
            task_path = root / "task.json"
            task_path.write_text(
                json.dumps(
                    {
                        "id": "WX-source",
                        "created_at": "2026-07-18T12:00:00+08:00",
                        "mode": "supplement",
                        "source_type": "url",
                        "url": "https://example.com/article",
                        "text": "",
                        "attachments": [],
                        "status": "processing",
                    }
                ),
                encoding="utf-8",
            )
            note = GeneratedNote(
                id="note-source",
                mode="supplement",
                capture_ids=["WX-source"],
                assets=[str(image)],
                sources=["https://example.com/article"],
                draft=NoteDraft("补充笔记", "未分类", ["测试"], "正文"),
                verification_needed=True,
            )

            written = MWebWriter(root / "mweb").write_generated(
                note,
                {"WX-source": Task.from_path(task_path)},
            )
            text = written.path.read_text(encoding="utf-8")
            self.assertIn("verification_needed: true", text)
            self.assertIn("https://example.com/article", text)
            self.assertIn("![source.jpg]", text)

    def test_page_images_and_comments_are_added_to_material(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page_image = root / "page.jpg"
            screenshot = root / "page.png"
            page_image.write_bytes(b"image")
            screenshot.write_bytes(b"screen")
            task_path = root / "task.json"
            task_path.write_text(
                json.dumps(
                    {
                        "id": "WX-page",
                        "created_at": "2026-07-18T12:00:00+08:00",
                        "mode": "auto",
                        "source_type": "url",
                        "url": "https://example.com/article",
                        "text": "",
                        "attachments": [],
                        "status": "processing",
                    }
                ),
                encoding="utf-8",
            )
            processor = Processor.__new__(Processor)
            processor.config = SimpleNamespace(
                processing=SimpleNamespace(page_screenshot_vision=True, max_page_screenshots=1)
            )
            processor.browser = ResultBrowser(
                BrowserResult(
                    title="标题",
                    final_url="https://example.com/article",
                    visible_text="正文内容",
                    screenshots=[screenshot],
                    assets=[page_image],
                    comments=["补充一个有效反例"],
                )
            )
            processor.ollama = PipelineOllama()

            material, source, assets = processor.collect_material(Task.from_path(task_path))

            self.assertEqual(source, "https://example.com/article")
            self.assertEqual(assets, [page_image, screenshot])
            self.assertIn("网页正文图片 page.jpg:\n图片内容", material)
            self.assertIn("公开评论（未经核验的用户观点）:\n- 补充一个有效反例", material)


if __name__ == "__main__":
    unittest.main()
