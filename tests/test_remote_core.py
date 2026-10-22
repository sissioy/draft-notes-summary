import tempfile
import time
import unittest
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from link_notes.browser_use import BrowserResult
from link_notes.bundle import BatchBundleWriter, category_folder_name
from link_notes.config import load_config
from link_notes.ollama import NoteDraft, OllamaClient
from link_notes.schedule import due_period
from link_notes.remote import LeaseLostError
from link_notes.server import _source_type, _validate_bundle
from link_notes.topics import GeneratedNote, TopicCard, TopicPipeline, cosine_similarity
from link_notes.worker import LeaseHeartbeat, RemoteWorker, extract_pdf, normalize_image


class FakeMergeOllama:
    def generate_json(self, prompt):
        return {"merge": True}


class LosingRemote:
    def __init__(self):
        self.calls = 0

    def heartbeat(self, batch_id, lease_id, stage):
        self.calls += 1
        if self.calls > 1:
            raise LeaseLostError("lost")


class ScreenshotBrowser:
    def __init__(self, screenshot):
        self.screenshot = screenshot

    def extract(self, url, capture_id):
        return BrowserResult(
            title="title",
            final_url=url,
            visible_text="visible text " * 10,
            screenshots=[self.screenshot],
        )


class VisionOllama:
    def describe_image(self, path, prompt):
        return f"vision:{path.name}"


def card(card_id, mode, title, embedding):
    return TopicCard(
        id=card_id,
        capture_ids=[f"capture-{card_id}"],
        mode=mode,
        title=title,
        summary=title,
        keywords=[title],
        material=title,
        sources=[],
        assets=[],
        embedding=embedding,
    )


class RemoteCoreTests(unittest.TestCase):
    def test_remote_config_defaults_are_loaded_for_legacy_config(self):
        config = load_config("tests/fixtures/local.toml")
        self.assertEqual(config.ollama.embedding_model, "bge-m3")
        self.assertEqual(config.processing.max_topics_per_capture, 3)
        self.assertIn("大模型", config.remote.categories)
        self.assertIn("未分类", config.mweb.categories)

    def test_weekly_schedule_catches_up_after_friday(self):
        period = due_period(datetime(2026, 7, 12, 4, tzinfo=UTC), "weekly")
        self.assertEqual(period.id, "2026-W28")
        self.assertEqual(period.cutoff.hour, 20)
        self.assertEqual(period.cutoff.weekday(), 4)

    def test_monthly_schedule_uses_previous_cutoff_before_month_end(self):
        period = due_period(datetime(2026, 7, 12, 4, tzinfo=UTC), "monthly")
        self.assertEqual(period.id, "2026-06")
        self.assertEqual(period.cutoff.day, 30)

    def test_clustering_never_crosses_modes(self):
        pipeline = TopicPipeline(FakeMergeOllama(), ["大模型"], 3, 0.75)
        cards = [
            card("1", "summary", "A", [1.0, 0.0]),
            card("2", "summary", "B", [0.99, 0.01]),
            card("3", "explain", "C", [1.0, 0.0]),
        ]
        clusters = pipeline.cluster(cards)
        self.assertEqual([len(item.cards) for item in clusters], [2, 1])
        self.assertEqual({item.mode for item in clusters}, {"summary", "explain"})

    def test_cosine_similarity(self):
        self.assertAlmostEqual(cosine_similarity([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(cosine_similarity([1, 0], [0, 1]), 0.0)

    def test_bundle_contains_category_note_digest_and_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "source.jpg"
            image.write_bytes(b"image")
            attachment = root / "source.txt"
            attachment.write_text("attachment", encoding="utf-8")
            topic = TopicCard(
                id="card-1",
                capture_ids=["capture-1"],
                mode="summary",
                title="主题",
                summary="摘要",
                keywords=["测试"],
                material="资料",
                sources=["https://example.com"],
                assets=[str(image), str(attachment)],
                embedding=[1.0, 0.0],
            )
            note = GeneratedNote(
                id="note-1",
                mode="summary",
                capture_ids=["capture-1"],
                assets=[str(image), str(attachment)],
                sources=["https://example.com"],
                draft=NoteDraft("标题", "投资理财/基础理论", ["测试"], "正文"),
            )
            digest = NoteDraft("2026-W28 总览", "每周五总结/2026", [], "总览正文")

            archive, manifest = BatchBundleWriter(root / "work").write(
                "2026-W28", [topic], [note], digest, [], ["capture-1"]
            )

            self.assertTrue(archive.exists())
            self.assertEqual(manifest["capture_statuses"]["capture-1"], "generated")
            self.assertEqual(category_folder_name("投资理财/基础理论"), "投资理财__基础理论")
            with zipfile.ZipFile(archive) as bundle:
                names = bundle.namelist()
                note_name = next(name for name in names if "notes/投资理财__基础理论/" in name and name.endswith(".md"))
                note_text = bundle.read(note_name).decode("utf-8")
            self.assertTrue(any(name.endswith("manifest.json") for name in names))
            self.assertTrue(any("notes/投资理财__基础理论/" in name and name.endswith(".md") for name in names))
            self.assertTrue(any("digest/2026-W28 总览.md" in name for name in names))
            self.assertIn("![source.jpg]", note_text)
            self.assertIn("[source.txt]", note_text)

    def test_bundle_validation_rejects_manifest_mismatch_and_unsafe_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bundle.zip"
            manifest = {"batch_id": "batch-1", "notes": []}
            with zipfile.ZipFile(path, "w") as bundle:
                bundle.writestr("batch-1/manifest.json", '{"batch_id":"batch-1","notes":[]}')
            _validate_bundle(path, "batch-1", manifest)
            with self.assertRaises(ValueError):
                _validate_bundle(path, "batch-1", {"batch_id": "batch-1", "notes": [1]})

            with zipfile.ZipFile(path, "w") as bundle:
                bundle.writestr("../manifest.json", "{}")
            with self.assertRaises(ValueError):
                _validate_bundle(path, "batch-1", manifest)

    def test_source_type_distinguishes_image_and_file(self):
        self.assertEqual(_source_type(False, False, True, True), "image")
        self.assertEqual(_source_type(False, False, True, False), "file")
        self.assertEqual(_source_type(True, False, True, False), "mixed")

    def test_heartbeat_detects_lost_lease(self):
        remote = LosingRemote()
        with LeaseHeartbeat(remote, "batch", "lease", interval=0.01) as heartbeat:
            time.sleep(0.03)
            with self.assertRaises(LeaseLostError):
                heartbeat.check()

    def test_pdf_text_and_scanned_page_paths(self):
        import fitz

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            text_pdf = root / "text.pdf"
            document = fitz.open()
            page = document.new_page()
            page.insert_text((72, 72), "Link Notes PDF text " * 10)
            document.save(text_pdf)
            document.close()

            text, images, warning = extract_pdf(text_pdf)
            self.assertIn("Link Notes PDF text", text)
            self.assertEqual(images, [])
            self.assertEqual(warning, "")

            scan_pdf = root / "scan.pdf"
            document = fitz.open()
            document.new_page()
            document.save(scan_pdf)
            document.close()
            text, images, warning = extract_pdf(scan_pdf)
            self.assertEqual(text, "")
            self.assertEqual(len(images), 1)
            self.assertTrue(images[0].is_file())
            self.assertEqual(warning, "")

    def test_gif_is_normalized_to_png(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "image.gif"
            Image.new("RGB", (4, 4), "red").save(source, "GIF")
            normalized = normalize_image(source)
            self.assertEqual(normalized.suffix, ".png")
            self.assertTrue(normalized.is_file())

    def test_remote_worker_uses_webpage_screenshot_vision(self):
        with tempfile.TemporaryDirectory() as tmp:
            screenshot = Path(tmp) / "page.png"
            screenshot.write_bytes(b"screenshot")
            worker = RemoteWorker.__new__(RemoteWorker)
            worker.config = load_config("config.example.toml")
            worker.ollama = VisionOllama()
            material, sources, assets, errors = worker._collect_capture(
                ScreenshotBrowser(screenshot),
                {"id": "capture", "text_content": "", "url": "https://example.com"},
                [],
            )
            self.assertIn("网页截图识别:\nvision:page.png", material)
            self.assertEqual(sources, ["https://example.com"])
            self.assertEqual(assets, [])
            self.assertEqual(errors, [])

    def test_ollama_unload_uses_zero_keep_alive(self):
        client = OllamaClient(load_config("config.example.toml").ollama)
        with patch.object(client, "_request", return_value={}) as request:
            client.unload("model")
        request.assert_called_once_with(
            "/api/generate",
            {"model": "model", "prompt": "", "stream": False, "keep_alive": 0},
        )


if __name__ == "__main__":
    unittest.main()
