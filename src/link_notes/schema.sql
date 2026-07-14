CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO settings (key, value)
VALUES ('frequency', 'weekly')
ON CONFLICT (key) DO NOTHING;

CREATE TABLE IF NOT EXISTS captures (
    id UUID PRIMARY KEY,
    telegram_chat_id TEXT NOT NULL,
    telegram_message_id BIGINT NOT NULL,
    media_group_id TEXT,
    mode TEXT CHECK (mode IN ('supplement', 'explain', 'summary')),
    source_type TEXT NOT NULL CHECK (source_type IN ('url', 'text', 'image', 'file', 'mixed')),
    text_content TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'awaiting_mode',
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ready_at TIMESTAMPTZ,
    mode_prompted_at TIMESTAMPTZ,
    purge_after TIMESTAMPTZ,
    purged_at TIMESTAMPTZ,
    UNIQUE (telegram_chat_id, telegram_message_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS captures_media_group_idx
ON captures (telegram_chat_id, media_group_id)
WHERE media_group_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS attachments (
    id UUID PRIMARY KEY,
    capture_id UUID NOT NULL REFERENCES captures(id) ON DELETE CASCADE,
    telegram_file_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    storage_path TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (capture_id, telegram_file_id)
);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    frequency TEXT NOT NULL,
    cutoff_at TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    lease_until TIMESTAMPTZ,
    worker_id TEXT,
    lease_id UUID,
    last_heartbeat_at TIMESTAMPTZ,
    processing_stage TEXT,
    result_path TEXT,
    result_sha256 TEXT,
    manifest JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ,
    delivery_message_id BIGINT,
    imported_at TIMESTAMPTZ,
    delete_after TIMESTAMPTZ
);

ALTER TABLE captures ADD COLUMN IF NOT EXISTS ready_at TIMESTAMPTZ;
ALTER TABLE captures ADD COLUMN IF NOT EXISTS mode_prompted_at TIMESTAMPTZ;
ALTER TABLE captures ADD COLUMN IF NOT EXISTS purged_at TIMESTAMPTZ;
ALTER TABLE captures DROP CONSTRAINT IF EXISTS captures_source_type_check;
ALTER TABLE captures ADD CONSTRAINT captures_source_type_check
CHECK (source_type IN ('url', 'text', 'image', 'file', 'mixed'));

ALTER TABLE batches ADD COLUMN IF NOT EXISTS lease_id UUID;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS last_heartbeat_at TIMESTAMPTZ;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS processing_stage TEXT;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS result_sha256 TEXT;
ALTER TABLE batches ADD COLUMN IF NOT EXISTS delivery_message_id BIGINT;

CREATE TABLE IF NOT EXISTS batch_captures (
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    capture_id UUID NOT NULL REFERENCES captures(id) ON DELETE CASCADE,
    PRIMARY KEY (batch_id, capture_id),
    UNIQUE (capture_id)
);

CREATE TABLE IF NOT EXISTS topic_cards (
    id UUID PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    keywords JSONB NOT NULL DEFAULT '[]'::jsonb,
    capture_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    embedding JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS notes (
    id UUID PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    mode TEXT NOT NULL,
    source_capture_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    output_path TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS failures (
    id BIGSERIAL PRIMARY KEY,
    batch_id TEXT REFERENCES batches(id) ON DELETE SET NULL,
    capture_id UUID REFERENCES captures(id) ON DELETE SET NULL,
    stage TEXT NOT NULL,
    error TEXT NOT NULL,
    retryable BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
