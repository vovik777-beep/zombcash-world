-- Independent bounded reconciliation cursor for late-arriving analytics rows.
ALTER TABLE analytics.archive_progress
  ADD COLUMN IF NOT EXISTS reconcile_cursor_ts timestamptz,
  ADD COLUMN IF NOT EXISTS reconcile_cursor_key text,
  ADD COLUMN IF NOT EXISTS reconcile_started_at timestamptz;
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conname = 'archive_progress_reconcile_cursor_pair_check'
      AND conrelid = 'analytics.archive_progress'::regclass
  ) THEN
    ALTER TABLE analytics.archive_progress
      ADD CONSTRAINT archive_progress_reconcile_cursor_pair_check
      CHECK ((reconcile_cursor_ts IS NULL) = (reconcile_cursor_key IS NULL));
  END IF;
END $$;
INSERT INTO analytics.schema_migrations(version, description)
VALUES ('20261219_004', 'Add independent bounded late-arrival reconciliation cursors')
ON CONFLICT (version) DO NOTHING;
