from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .schedule import Period


class Database:
    def __init__(self, url: str):
        self.url = url

    def connect(self):
        return psycopg.connect(self.url, row_factory=dict_row)

    def init_schema(self) -> None:
        schema = files("link_notes").joinpath("schema.sql").read_text(encoding="utf-8")
        with self.connect() as conn:
            for statement in schema.split(";"):
                if statement.strip():
                    conn.execute(statement)

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                """,
                (key, value),
            )

    def save_capture(
        self,
        *,
        chat_id: str,
        message_id: int,
        media_group_id: str | None,
        source_type: str,
        text: str,
        url: str,
        created_at: datetime,
        purge_after: datetime,
    ) -> tuple[str, bool]:
        with self.connect() as conn:
            with conn.transaction():
                if media_group_id:
                    capture_id = uuid.uuid4()
                    row = conn.execute(
                        """
                        INSERT INTO captures (
                            id, telegram_chat_id, telegram_message_id, media_group_id,
                            source_type, text_content, url, created_at, purge_after
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (telegram_chat_id, media_group_id)
                        WHERE media_group_id IS NOT NULL
                        DO UPDATE SET
                            text_content = CASE
                                WHEN EXCLUDED.text_content = '' THEN captures.text_content
                                ELSE EXCLUDED.text_content
                            END,
                            url = CASE WHEN EXCLUDED.url = '' THEN captures.url ELSE EXCLUDED.url END,
                            source_type = 'mixed', updated_at = now(),
                            purge_after = GREATEST(captures.purge_after, EXCLUDED.purge_after)
                        RETURNING id
                        """,
                        (
                            capture_id,
                            chat_id,
                            message_id,
                            media_group_id,
                            source_type,
                            text,
                            url,
                            created_at,
                            purge_after,
                        ),
                    ).fetchone()
                    return str(row["id"]), row["id"] == capture_id
                capture_id = uuid.uuid4()
                row = conn.execute(
                    """
                    INSERT INTO captures (
                        id, telegram_chat_id, telegram_message_id, media_group_id,
                        source_type, text_content, url, created_at, purge_after
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (telegram_chat_id, telegram_message_id) DO NOTHING
                    RETURNING id
                    """,
                    (
                        capture_id,
                        chat_id,
                        message_id,
                        media_group_id,
                        source_type,
                        text,
                        url,
                        created_at,
                        purge_after,
                    ),
                ).fetchone()
                if row:
                    return str(row["id"]), True
                existing = conn.execute(
                    "SELECT id FROM captures WHERE telegram_chat_id = %s AND telegram_message_id = %s",
                    (chat_id, message_id),
                ).fetchone()
                return str(existing["id"]), False

    def add_attachment(
        self,
        *,
        capture_id: str,
        telegram_file_id: str,
        filename: str,
        mime_type: str,
        storage_path: str,
        size_bytes: int,
        sha256: str,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO attachments (
                    id, capture_id, telegram_file_id, filename, mime_type,
                    storage_path, size_bytes, sha256
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (capture_id, telegram_file_id) DO NOTHING
                """,
                (
                    uuid.uuid4(),
                    capture_id,
                    telegram_file_id,
                    filename,
                    mime_type,
                    storage_path,
                    size_bytes,
                    sha256,
                ),
            )

    def has_attachment(self, capture_id: str, telegram_file_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM attachments WHERE capture_id = %s AND telegram_file_id = %s",
                (capture_id, telegram_file_id),
            ).fetchone()
        return bool(row)

    def mark_capture_ready(self, capture_id: str, delay_seconds: int = 0) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE captures
                SET ready_at = now() + (%s * interval '1 second'), updated_at = now()
                WHERE id = %s
                """,
                (delay_seconds, capture_id),
            )

    def unprompted_captures(self, limit: int = 10) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id FROM captures
                WHERE status = 'awaiting_mode' AND mode IS NULL
                  AND mode_prompted_at IS NULL AND ready_at IS NOT NULL AND purged_at IS NULL
                ORDER BY created_at LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def mark_mode_prompted(self, capture_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE captures SET mode_prompted_at = now(), updated_at = now() WHERE id = %s",
                (capture_id,),
            )

    def set_capture_mode(self, capture_id: str, mode: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                UPDATE captures SET mode = %s, status = 'pending', updated_at = now()
                WHERE id = %s AND status IN ('awaiting_mode', 'pending')
                RETURNING id
                """,
                (mode, capture_id),
            ).fetchone()
        return bool(row)

    def counts(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute("SELECT status, count(*) AS count FROM captures GROUP BY status").fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    def create_batch(self, period: Period) -> bool:
        with self.connect() as conn:
            with conn.transaction():
                row = conn.execute(
                    """
                    INSERT INTO batches (id, frequency, cutoff_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    RETURNING id
                    """,
                    (period.id, period.frequency, period.cutoff),
                ).fetchone()
                if not row:
                    return False
                captures = conn.execute(
                    """
                    SELECT id FROM captures
                    WHERE status = 'pending' AND mode IS NOT NULL
                      AND ready_at IS NOT NULL AND ready_at <= now() AND created_at <= %s
                    ORDER BY created_at, id
                    FOR UPDATE SKIP LOCKED
                    """,
                    (period.cutoff,),
                ).fetchall()
                if not captures:
                    conn.execute("DELETE FROM batches WHERE id = %s", (period.id,))
                    return False
                for capture in captures:
                    conn.execute(
                        "INSERT INTO batch_captures (batch_id, capture_id) VALUES (%s, %s)",
                        (period.id, capture["id"]),
                    )
                    conn.execute(
                        "UPDATE captures SET status = 'batched', updated_at = now() WHERE id = %s",
                        (capture["id"],),
                    )
        return True

    def create_manual_batch(self, now: datetime) -> str | None:
        batch_id = f"manual-{now.strftime('%Y%m%d-%H%M%S')}"
        period = Period(batch_id, "manual", now)
        return batch_id if self.create_batch(period) else None

    def lease_next_batch(self, worker_id: str, lease_minutes: int = 90) -> dict[str, Any] | None:
        with self.connect() as conn:
            with conn.transaction():
                exhausted = conn.execute(
                    """
                    UPDATE batches SET status = 'failed', lease_until = NULL,
                        processing_stage = 'lease-expired'
                    WHERE status = 'processing' AND lease_until < now() AND attempts >= 3
                    RETURNING id
                    """
                ).fetchall()
                for item in exhausted:
                    conn.execute(
                        """
                        INSERT INTO failures (batch_id, stage, error, retryable)
                        VALUES (%s, 'lease', 'worker lease expired after maximum attempts', false)
                        """,
                        (item["id"],),
                    )
                    conn.execute(
                        """
                        UPDATE captures SET status = 'failed', updated_at = now()
                        WHERE id IN (SELECT capture_id FROM batch_captures WHERE batch_id = %s)
                        """,
                        (item["id"],),
                    )
                row = conn.execute(
                    """
                    SELECT * FROM batches
                    WHERE (status = 'pending' AND attempts < 3)
                       OR (status = 'processing' AND lease_until < now() AND attempts < 3)
                    ORDER BY cutoff_at, created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """
                ).fetchone()
                if not row:
                    return None
                lease_id = uuid.uuid4()
                leased = conn.execute(
                    """
                    UPDATE batches
                    SET status = 'processing', worker_id = %s,
                        lease_id = %s, attempts = attempts + 1,
                        lease_until = now() + (%s * interval '1 minute'),
                        last_heartbeat_at = now(), processing_stage = 'leased'
                    WHERE id = %s
                    RETURNING *
                    """,
                    (worker_id, lease_id, lease_minutes, row["id"]),
                ).fetchone()
        return dict(leased)

    def batch_payload(self, batch_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            batch = conn.execute("SELECT * FROM batches WHERE id = %s", (batch_id,)).fetchone()
            if not batch:
                return None
            captures = conn.execute(
                """
                SELECT c.* FROM captures c
                JOIN batch_captures bc ON bc.capture_id = c.id
                WHERE bc.batch_id = %s ORDER BY c.created_at, c.id
                """,
                (batch_id,),
            ).fetchall()
            capture_ids = [row["id"] for row in captures]
            attachments = []
            if capture_ids:
                attachments = conn.execute(
                    "SELECT * FROM attachments WHERE capture_id = ANY(%s) ORDER BY created_at, id",
                    (capture_ids,),
                ).fetchall()
        by_capture: dict[str, list[dict[str, Any]]] = {}
        for item in attachments:
            by_capture.setdefault(str(item["capture_id"]), []).append(_jsonable(dict(item)))
        payload_captures = []
        for capture in captures:
            item = _jsonable(dict(capture))
            item["attachments"] = by_capture.get(str(capture["id"]), [])
            payload_captures.append(item)
        return {"batch": _jsonable(dict(batch)), "captures": payload_captures}

    def renew_lease(
        self,
        batch_id: str,
        worker_id: str,
        lease_id: str,
        stage: str,
        lease_minutes: int = 90,
    ) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                UPDATE batches
                SET lease_until = now() + (%s * interval '1 minute'),
                    last_heartbeat_at = now(), processing_stage = %s
                WHERE id = %s AND status = 'processing' AND worker_id = %s
                  AND lease_id = %s AND lease_until >= now()
                RETURNING id
                """,
                (lease_minutes, stage[:80], batch_id, worker_id, lease_id),
            ).fetchone()
        return bool(row)

    def attachment(self, attachment_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM attachments WHERE id = %s", (attachment_id,)).fetchone()
        return dict(row) if row else None

    def complete_batch(
        self,
        batch_id: str,
        worker_id: str,
        lease_id: str,
        result_path: str,
        result_sha256: str,
        manifest: dict[str, Any],
    ) -> bool:
        with self.connect() as conn:
            with conn.transaction():
                batch = conn.execute(
                    """
                    UPDATE batches
                    SET status = 'completed', result_path = %s, result_sha256 = %s, manifest = %s,
                        completed_at = now(), lease_until = NULL, processing_stage = 'completed'
                    WHERE id = %s AND status = 'processing' AND worker_id = %s
                      AND lease_id = %s AND lease_until >= now()
                    RETURNING id
                    """,
                    (
                        result_path,
                        result_sha256,
                        json.dumps(manifest, ensure_ascii=False),
                        batch_id,
                        worker_id,
                        lease_id,
                    ),
                ).fetchone()
                if not batch:
                    return False
                for card in manifest.get("topic_cards", []):
                    conn.execute(
                        """
                        INSERT INTO topic_cards (id, batch_id, mode, title, summary, keywords, capture_ids, embedding)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        (
                            card["id"], batch_id, card["mode"], card["title"], card["summary"],
                            json.dumps(card.get("keywords", []), ensure_ascii=False),
                            json.dumps(card.get("capture_ids", [])),
                            json.dumps(card.get("embedding", [])),
                        ),
                    )
                for note in manifest.get("notes", []):
                    conn.execute(
                        """
                        INSERT INTO notes (id, batch_id, title, category, mode, source_capture_ids, output_path)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        (
                            note["id"], batch_id, note["title"], note["category"], note["mode"],
                            json.dumps(note.get("capture_ids", [])), note["output_path"],
                        ),
                    )
                statuses = manifest.get("capture_statuses", {})
                for capture_id, status in statuses.items():
                    conn.execute(
                        "UPDATE captures SET status = %s, updated_at = now() WHERE id = %s",
                        (status, capture_id),
                    )
        return True

    def fail_batch(
        self,
        batch_id: str,
        worker_id: str,
        lease_id: str,
        stage: str,
        error: str,
        retryable: bool,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            with conn.transaction():
                batch = conn.execute("SELECT * FROM batches WHERE id = %s FOR UPDATE", (batch_id,)).fetchone()
                if not batch:
                    return None
                if batch["status"] in {"completed", "archived"}:
                    return {"status": str(batch["status"]), "attempts": int(batch["attempts"])}
                if (
                    batch["status"] != "processing"
                    or str(batch.get("worker_id") or "") != worker_id
                    or str(batch.get("lease_id") or "") != lease_id
                    or not batch.get("lease_until")
                    or batch["lease_until"] < datetime.now(batch["lease_until"].tzinfo)
                ):
                    return {"status": "lease_lost", "attempts": int(batch["attempts"])}
                attempts = int(batch["attempts"])
                retry = retryable and attempts < 3
                status = "pending" if retry else "failed"
                conn.execute(
                    """
                    UPDATE batches SET status = %s, attempts = %s, lease_until = NULL
                    WHERE id = %s
                    """,
                    (status, attempts, batch_id),
                )
                conn.execute(
                    "INSERT INTO failures (batch_id, stage, error, retryable) VALUES (%s, %s, %s, %s)",
                    (batch_id, stage, error[:4000], retry),
                )
                if not retry:
                    conn.execute(
                        """
                        UPDATE captures SET status = 'failed', updated_at = now()
                        WHERE id IN (SELECT capture_id FROM batch_captures WHERE batch_id = %s)
                        """,
                        (batch_id,),
                    )
        return {"status": status, "attempts": attempts}

    def mark_imported(self, batch_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                """
                UPDATE batches SET status = 'archived', imported_at = now()
                WHERE id = %s AND status = 'completed'
                RETURNING id
                """,
                (batch_id,),
            ).fetchone()
        return bool(row)

    def mark_delivered(self, batch_id: str, message_id: int, retention_days: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE batches SET delivered_at = now(), delivery_message_id = %s,
                    delete_after = now() + (%s * interval '1 day')
                WHERE id = %s
                """,
                (message_id, retention_days, batch_id),
            )

    def undelivered_results(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, result_path FROM batches
                WHERE status IN ('completed', 'archived')
                  AND result_path IS NOT NULL AND delivered_at IS NULL
                ORDER BY completed_at LIMIT 5
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def referenced_result_paths(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT result_path FROM batches WHERE result_path IS NOT NULL"
            ).fetchall()
        return {str(row["result_path"]) for row in rows}

    def purge_expired(self, now: datetime) -> tuple[list[str], list[str]]:
        with self.connect() as conn:
            with conn.transaction():
                captures = conn.execute(
                    """
                    SELECT id FROM captures
                    WHERE purge_after < %s AND purged_at IS NULL
                    FOR UPDATE
                    """,
                    (now,),
                ).fetchall()
                capture_ids = [row["id"] for row in captures]
                raw = []
                if capture_ids:
                    stale = conn.execute(
                        """
                        SELECT id FROM captures
                        WHERE id = ANY(%s) AND status NOT IN ('generated', 'manual', 'failed', 'imported', 'expired')
                        """,
                        (capture_ids,),
                    ).fetchall()
                    for item in stale:
                        conn.execute(
                            """
                            INSERT INTO failures (capture_id, stage, error, retryable)
                            VALUES (%s, 'retention', 'raw content expired before processing completed', false)
                            """,
                            (item["id"],),
                        )
                        conn.execute(
                            """
                            UPDATE batches SET status = 'failed', lease_until = NULL,
                                processing_stage = 'retention-expired'
                            WHERE status IN ('pending', 'processing')
                              AND id IN (
                                  SELECT batch_id FROM batch_captures WHERE capture_id = %s
                              )
                            """,
                            (item["id"],),
                        )
                    raw = conn.execute(
                        "SELECT storage_path FROM attachments WHERE capture_id = ANY(%s)",
                        (capture_ids,),
                    ).fetchall()
                    conn.execute("DELETE FROM attachments WHERE capture_id = ANY(%s)", (capture_ids,))
                    conn.execute(
                        """
                        UPDATE captures
                        SET text_content = '', purge_after = NULL, purged_at = now(), updated_at = now(),
                            status = CASE
                                WHEN status IN ('generated', 'manual', 'failed', 'imported') THEN status
                                ELSE 'expired'
                            END
                        WHERE id = ANY(%s)
                        """,
                        (capture_ids,),
                    )
                results = conn.execute(
                    "SELECT id, result_path FROM batches WHERE delete_after < %s AND result_path IS NOT NULL",
                    (now,),
                ).fetchall()
                result_ids = [row["id"] for row in results]
                if result_ids:
                    conn.execute("UPDATE batches SET result_path = NULL WHERE id = ANY(%s)", (result_ids,))
        return [str(row["storage_path"]) for row in raw], [str(row["result_path"]) for row in results]

    def readiness(self) -> None:
        with self.connect() as conn:
            conn.execute("SELECT 1").fetchone()

    def status_summary(self) -> dict[str, Any]:
        with self.connect() as conn:
            capture_rows = conn.execute(
                "SELECT status, count(*) AS count FROM captures GROUP BY status"
            ).fetchall()
            current = conn.execute(
                """
                SELECT id, worker_id, processing_stage, last_heartbeat_at, lease_until
                FROM batches WHERE status = 'processing'
                ORDER BY created_at LIMIT 1
                """
            ).fetchone()
            latest = conn.execute(
                """
                SELECT id, status, completed_at, delivered_at, delete_after
                FROM batches WHERE completed_at IS NOT NULL
                ORDER BY completed_at DESC LIMIT 1
                """
            ).fetchone()
        return {
            "captures": {str(row["status"]): int(row["count"]) for row in capture_rows},
            "current": _jsonable(dict(current)) if current else None,
            "latest": _jsonable(dict(latest)) if latest else None,
        }


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, (datetime, uuid.UUID)):
        return str(value)
    return value
