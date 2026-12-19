-- Resumable keyset progress for the isolated analytics archive.
CREATE TABLE IF NOT EXISTS analytics.archive_progress (
  source_table text PRIMARY KEY,
  cursor_ts timestamptz,
  cursor_key text,
  backfill_complete boolean NOT NULL DEFAULT false,
  rows_archived bigint NOT NULL DEFAULT 0,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CHECK ((cursor_ts IS NULL) = (cursor_key IS NULL))
);
CREATE INDEX IF NOT EXISTS archive_progress_updated_idx
  ON analytics.archive_progress (updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS sniper_discovery_snapshots_source_version_uidx
  ON analytics.sniper_discovery_snapshots (mint, source_updated_at);
INSERT INTO analytics.schema_migrations(version, description)
VALUES ('20261219_003', 'Persisted keyset cursors and idempotent Discovery snapshots')
ON CONFLICT (version) DO NOTHING;
