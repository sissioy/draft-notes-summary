import base64
import json
import tempfile
import unittest
from pathlib import Path

from link_notes.browser_use import BrowserResult
from link_notes.constants import CATEGORIES
from link_notes.markdown import MWebWriter, safe_filename
from link_notes.ollama import NoteDraft, extract_json
from link_notes.processor import Processor
from link_notes.queue import QueueStore
from link_notes.task import Task
from link_notes.xiaohongshu import (
    download_image,
    extract_note_text,
    filter_live_images,
    is_emoji_image,
    is_login_or_blocked,
    is_xiaohongshu_url,
)


class FakeLocator:
    def __init__(self, text: str):
        self.text = text

    @property
    def first(self):
        return self

    def count(self):
        return 1 if self.text else 0

    def is_visible(self, timeout=None):
        return bool(self.text)

    def inner_text(self, timeout=None):
        return self.text


class FakeSelectorPage:
    def __init__(self, values):
        self.values = values

    def evaluate(self, script):
        return {}

    def locator(self, selector):
        return FakeLocator(self.values.get(selector, ""))


class FakeBrowser:
    def __init__(self, result):
        self.result = result

    def extract(self, url, task_id):
        return self.result


class FakeOllama:
    def describe_image(self, image, prompt):
        return "图片识别文本"


class CoreTests(unittest.TestCase):
    def test_extract_json_from_fenced_output(self):
        text = '```json\n{"title":"A","category":"未分类","tags":["x"],"body":"B"}\n```'
        self.assertEqual(extract_json(text)["title"], "A")

    def test_safe_filename(self):
        self.assertEqual(safe_filename('a/b:c*"d?'), "a_b_c__d_")

    def test_queue_claim_and_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "queue"
            mweb = Path(tmp) / "mweb"
            store = QueueStore(root, mweb)
            store.init_dirs()
            task_path = store.pending / "LN-1.json"
            task_path.write_text(
                json.dumps(
                    {
                        "id": "LN-1",
                        "created_at": "2026-05-16T22:30:00+08:00",
                        "mode": "summary",
                        "source_type": "text",
                        "url": "",
                        "text": "hello",
                        "attachments": [],
                        "status": "pending",
                    }
                ),
                encoding="utf-8",
            )

            task = store.claim(task_path)
            self.assertFalse(task_path.exists())
            self.assertTrue(task.path.exists())
            done = store.mark_done(task)
            self.assertTrue(done.exists())
            self.assertEqual(json.loads(done.read_text(encoding="utf-8"))["status"], "done")

    def test_mweb_writer_clamps_category(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mweb"
            task_file = Path(tmp) / "task.json"
            task_file.write_text(
                json.dumps(
                    {
                        "id": "LN-1",
                        "created_at": "2026-05-16T22:30:00+08:00",
                        "mode": "summary",
                        "source_type": "text",
                        "url": "",
                        "text": "hello",
                        "attachments": [],
                        "status": "processing",
                    }
                ),
                encoding="utf-8",
            )
            task = Task.from_path(task_file)
            note = MWebWriter(root).write(
                task,
                NoteDraft("Title", "Other", ["tag"], "Body"),
                "",
                [],
            )
            self.assertEqual(note.category, "未分类")
            self.assertTrue(note.path.exists())
            self.assertIn("Body", note.path.read_text(encoding="utf-8"))

    def test_categories_are_expected(self):
        self.assertEqual(
            CATEGORIES,
            ["VibeCoding", "模型算法", "投资理财", "tk创业", "脑科学", "生活智慧", "未分类"],
        )

    def test_xiaohongshu_url_detection(self):
        self.assertTrue(is_xiaohongshu_url("https://www.xiaohongshu.com/explore/abc"))
        self.assertTrue(is_xiaohongshu_url("https://xhslink.com/a/b"))
        self.assertFalse(is_xiaohongshu_url("https://example.com/xiaohongshu.com"))

    def test_xiaohongshu_block_detection(self):
        self.assertTrue(is_login_or_blocked(""))
        self.assertTrue(is_login_or_blocked("扫码登录后查看"))
        self.assertTrue(is_login_or_blocked("captcha verify"))
        self.assertFalse(is_login_or_blocked("这是正常的小红书正文内容"))

    def test_xiaohongshu_extract_note_text_from_selectors(self):
        page = FakeSelectorPage(
            {
                ".note-content .title": "  标题  ",
                ".note-text": " 第一行\n\n 第二行 ",
            }
        )

        title, content = extract_note_text(page)

        self.assertEqual(title, "标题")
        self.assertEqual(content, "第一行\n第二行")

    def test_xiaohongshu_image_filters(self):
        static = "https://sns-webpic-qc.xhscdn.com/1040g2sg31hxyzabcxyzabcxyzabcxyzabc.jpg"
        live = "https://sns-webpic-qc.xhscdn.com/1040g2sg31hxyzabcxyzabcxyzabcxyzabc_live.webp"
        emoji = "https://fe-static.xhscdn.com/emoji/smile.png"

        self.assertTrue(is_emoji_image(emoji))
        self.assertEqual(filter_live_images([live, static]), [static])

    def test_xiaohongshu_download_image_returns_asset_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image.jpg"
            payload = base64.b64encode(b"image-data").decode("ascii")

            download_image(f"data:image/jpeg;base64,{payload}", path, "", "")

            self.assertEqual(path.read_bytes(), b"image-data")

    def test_xiaohongshu_material_only_sends_title_body_and_image_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_path = Path(tmp) / "task.json"
            image = Path(tmp) / "image.jpg"
            screenshot = Path(tmp) / "page.png"
            image.write_bytes(b"image")
            screenshot.write_bytes(b"screenshot")
            task_path.write_text(
                json.dumps(
                    {
                        "id": "LN-XHS",
                        "created_at": "2026-05-16T22:30:00+08:00",
                        "mode": "summary",
                        "source_type": "mixed",
                        "url": "https://xhslink.com/abc",
                        "text": "额外用户文本",
                        "attachments": ["assets/extra.jpg"],
                        "status": "processing",
                    }
                ),
                encoding="utf-8",
            )
            processor = Processor.__new__(Processor)
            processor.browser = FakeBrowser(
                BrowserResult(
                    title="标题",
                    final_url="https://www.xiaohongshu.com/explore/abc",
                    visible_text="正文",
                    screenshots=[screenshot],
                    assets=[image],
                    metadata={"source": "xiaohongshu"},
                )
            )
            processor.ollama = FakeOllama()

            material, source_url, assets = processor.collect_material(Task.from_path(task_path))

            self.assertEqual(source_url, "https://www.xiaohongshu.com/explore/abc")
            self.assertEqual(assets, [image])
            self.assertIn("小红书标题:\n标题", material)
            self.assertIn("正文:\n正文", material)
            self.assertIn("图片识别结果:\n图片识别文本", material)
            self.assertNotIn("网页标题", material)
            self.assertNotIn("网页可见文字", material)
            self.assertNotIn("来源链接", material)
            self.assertNotIn("作者", material)
            self.assertNotIn("用户文本", material)
            self.assertNotIn("extra.jpg", material)


if __name__ == "__main__":
    unittest.main()
