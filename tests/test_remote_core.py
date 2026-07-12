import tempfile
import unittest
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from link_notes.bundle import BatchBundleWriter, category_folder_name
from link_notes.config import load_config
from link_notes.ollama import NoteDraft
from link_notes.schedule import due_period
from link_notes.topics import GeneratedNote, TopicCard, TopicPipeline, cosine_similarity


class FakeMergeOllama:
    def generate_json(self, prompt):
        return {"merge": True}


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
            topic = TopicCard(
                id="card-1",
                capture_ids=["capture-1"],
                mode="summary",
                title="主题",
                summary="摘要",
                keywords=["测试"],
                material="资料",
                sources=["https://example.com"],
                assets=[str(image)],
                embedding=[1.0, 0.0],
            )
            note = GeneratedNote(
                id="note-1",
                mode="summary",
                capture_ids=["capture-1"],
                assets=[str(image)],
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
            self.assertTrue(any(name.endswith("manifest.json") for name in names))
            self.assertTrue(any("notes/投资理财__基础理论/" in name and name.endswith(".md") for name in names))
            self.assertTrue(any("digest/2026-W28 总览.md" in name for name in names))


if __name__ == "__main__":
    unittest.main()
