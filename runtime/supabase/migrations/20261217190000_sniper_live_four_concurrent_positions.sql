-- Raise the explicitly armed Live sniper capacity to four concurrent positions.
-- Per-trade size, slippage, entry filters, and safety guards remain unchanged.
UPDATE sniper.user_settings
SET max_open_positions = 4,
    updated_at = pg_catalog.now()
WHERE mode = 'live'
  AND enabled IS TRUE
  AND live_armed IS TRUE
  AND max_open_positions < 4;
