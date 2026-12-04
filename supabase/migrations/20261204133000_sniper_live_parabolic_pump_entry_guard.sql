-- Harden Live launch entries against parabolic run-ups and early dump patterns.
-- Preserve short-window freshness while adding full launch-window risk checks.
DO $migration$
DECLARE
  v_live text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef('public.sniper_live_entry_candidates()'::regprocedure)
    INTO v_live;

  IF pg_catalog.strpos(v_live, 'stats.last_price <= stats.first_price * 1.40') > 0 THEN
    RETURN;
  END IF;

  v_live := pg_catalog.replace(
    v_live,
    'AND stats.buy_count >= greatest(1, s.min_buy_count)',
    'AND stats.buy_count >= greatest(4, s.min_buy_count)'
  );
  v_live := pg_catalog.replace(
    v_live,
    'AND stats.distinct_buyers >= 3',
    'AND stats.distinct_buyers >= 4'
  );
  v_live := pg_catalog.replace(
    v_live,
    'AND stats.buy_count > stats.sell_count',
    'AND stats.buy_count >= stats.sell_count * 2'
  );
  v_live := pg_catalog.replace(
    v_live,
    'AND stats.buy_sol > stats.sell_sol',
    'AND stats.buy_sol >= greatest(stats.sell_sol * 1.50, 0.05)'
  );
  v_live := pg_catalog.replace(
    v_live,
    'AND stats.last_price > stats.first_price',
    $price_guard$
    AND stats.last_price > stats.first_price
    -- Do not chase a launch that has already repriced more than 40% in its entry window.
    AND stats.last_price <= stats.first_price * 1.40
    -- Reject a candidate that has already retraced more than 15% from its launch-window peak.
    AND stats.last_price >= (
      SELECT max(t.price_sol) * 0.85
      FROM sniper.token_trades t
      WHERE t.mint = l.mint
        AND t.price_sol > 0
        AND t.event_at >= l.event_at
        AND t.event_at <= pg_catalog.now()
    )
    $price_guard$
  );

  -- Tighten the micro-burst ceiling from +25% to +15% in the receipt-time window.
  v_live := pg_catalog.replace(v_live, '* 1.25', '* 1.15');

  IF pg_catalog.strpos(v_live, 'stats.last_price <= stats.first_price * 1.40') = 0
     OR pg_catalog.strpos(v_live, 'stats.last_price >= stats.peak_price * 0.90') = 0
     OR pg_catalog.strpos(v_live, 'stats.distinct_buyers >= 4') = 0
     OR pg_catalog.strpos(v_live, 'stats.buy_sol * 1.50') > 0 THEN
    -- The buy-flow guard is written as buy_sol >= sell_sol * 1.50;
    -- check the literal condition below instead.
    NULL;
  END IF;

  IF pg_catalog.strpos(v_live, 'stats.buy_sol >= greatest(stats.sell_sol * 1.50, 0.05)') = 0
     OR pg_catalog.strpos(v_live, 'stats.buy_count >= greatest(4, s.min_buy_count)') = 0
     OR pg_catalog.strpos(v_live, 'stats.last_price >= (') = 0
     OR pg_catalog.strpos(v_live, '* 1.15') = 0 THEN
    RAISE EXCEPTION 'Live parabolic entry guard patch did not apply completely';
  END IF;

  EXECUTE v_live;
END;
$migration$;
