import os
import unittest
from datetime import UTC, datetime, timedelta

from link_notes.database import Database


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")


@unittest.skipUnless(TEST_DATABASE_URL, "TEST_DATABASE_URL is not configured")
class DatabaseIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = Database(TEST_DATABASE_URL)
        cls.database.init_schema()

    def setUp(self):
        with self.database.connect() as conn:
            conn.execute(
                """
                TRUNCATE failures, notes, topic_cards, batch_captures,
                    batches, attachments, captures RESTART IDENTITY CASCADE
                """
            )

    def capture(self, message_id=1, media_group_id=None, created_at=None):
        created_at = created_at or datetime.now(UTC)
        return self.database.save_capture(
            chat_id="1",
            message_id=message_id,
            media_group_id=media_group_id,
            source_type="text" if media_group_id is None else "image",
            text="content",
            url="",
            created_at=created_at,
            purge_after=created_at + timedelta(days=90),
        )

    def test_album_merges_and_waits_until_ready(self):
        first, created = self.capture(1, "album")
        second, second_created = self.capture(2, "album")
        self.assertTrue(created)
        self.assertFalse(second_created)
        self.assertEqual(first, second)

        self.database.set_capture_mode(first, "summary")
        self.database.mark_capture_ready(first, 60)
        self.assertIsNone(self.database.create_manual_batch(datetime.now(UTC)))
        self.database.mark_capture_ready(first)
        self.assertIsNotNone(self.database.create_manual_batch(datetime.now(UTC)))

    def test_stale_lease_cannot_renew_fail_or_complete(self):
        capture_id, _ = self.capture()
        self.database.set_capture_mode(capture_id, "summary")
        self.database.mark_capture_ready(capture_id)
        batch_id = self.database.create_manual_batch(datetime.now(UTC))
        batch = self.database.lease_next_batch("worker")
        lease_id = str(batch["lease_id"])

        self.assertFalse(self.database.renew_lease(batch_id, "worker", "00000000-0000-0000-0000-000000000000", "x"))
        failed = self.database.fail_batch(
            batch_id,
            "worker",
            "00000000-0000-0000-0000-000000000000",
            "worker",
            "stale",
            True,
        )
        self.assertEqual(failed["status"], "lease_lost")
        self.assertFalse(
            self.database.complete_batch(
                batch_id,
                "worker",
                "00000000-0000-0000-0000-000000000000",
                "results/stale.zip",
                "0" * 64,
                {"capture_statuses": {}},
            )
        )
        self.assertTrue(self.database.renew_lease(batch_id, "worker", lease_id, "topics"))

    def test_retention_expires_unfinished_capture(self):
        created_at = datetime.now(UTC) - timedelta(days=91)
        capture_id, _ = self.capture(created_at=created_at)
        raw, results = self.database.purge_expired(datetime.now(UTC))
        self.assertEqual(raw, [])
        self.assertEqual(results, [])
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT status, text_content, purged_at FROM captures WHERE id = %s",
                (capture_id,),
            ).fetchone()
        self.assertEqual(row["status"], "expired")
        self.assertEqual(row["text_content"], "")
        self.assertIsNotNone(row["purged_at"])


if __name__ == "__main__":
    unittest.main()
