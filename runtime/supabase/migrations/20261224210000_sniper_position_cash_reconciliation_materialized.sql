-- Persist exact wallet-cash reconciliation on each position.
-- Dashboard snapshot aggregates only the persisted position columns.
-- History RPC is a read-only projection of sniper.positions: no ledger joins,
-- cash aggregation, LATERAL subqueries, or per-request P/L calculations.

ALTER TABLE sniper.positions
  ADD COLUMN IF NOT EXISTS wallet_cash_fill_count bigint NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS wallet_cash_matched_count bigint NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS wallet_cash_buy_count bigint NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS wallet_cash_sell_count bigint NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS wallet_cash_quote_count bigint NOT NULL DEFAULT 0,
  ADD COLUMN IF NOT EXISTS wallet_cash_reconciled boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS wallet_cash_buy_debit_sol numeric,
  ADD COLUMN IF NOT EXISTS wallet_cash_sell_credit_sol numeric,
  ADD COLUMN IF NOT EXISTS wallet_cash_net_sol numeric,
  ADD COLUMN IF NOT EXISTS wallet_cash_pnl_pct numeric,
  ADD COLUMN IF NOT EXISTS wallet_cash_reconciled_at timestamptz,
  ADD COLUMN IF NOT EXISTS history_token_name text,
  ADD COLUMN IF NOT EXISTS history_token_symbol text,
  ADD COLUMN IF NOT EXISTS history_entry_strategy text,
  ADD COLUMN IF NOT EXISTS history_dex_idle_exit_seconds integer;

CREATE OR REPLACE FUNCTION public.sniper_position_cash_reconciliation_refresh(
  p_position_id uuid
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_fill_count bigint := 0;
  v_matched_count bigint := 0;
  v_buy_count bigint := 0;
  v_sell_count bigint := 0;
  v_quote_count bigint := 0;
  v_buy_debit_sol numeric := 0;
  v_sell_credit_sol numeric := 0;
  v_net_sol numeric := 0;
  v_complete boolean := false;
BEGIN
  IF p_position_id IS NULL THEN
    RETURN;
  END IF;

  SELECT
    count(*)::bigint,
    count(wt.net_lamports)::bigint,
    count(*) FILTER (WHERE f.side = 'buy')::bigint,
    count(*) FILTER (WHERE f.side = 'sell')::bigint,
    count(*) FILTER (WHERE f.quote_mint IS NOT NULL)::bigint,
    coalesce(sum(-wt.net_lamports::numeric) FILTER (WHERE f.side = 'buy'), 0) / 1000000000,
    coalesce(sum(wt.net_lamports::numeric) FILTER (WHERE f.side = 'sell'), 0) / 1000000000,
    coalesce(sum(wt.net_lamports::numeric), 0) / 1000000000
  INTO
    v_fill_count, v_matched_count, v_buy_count, v_sell_count, v_quote_count,
    v_buy_debit_sol, v_sell_credit_sol, v_net_sol
  FROM sniper.live_order_fills f
  JOIN sniper.positions pos
    ON pos.id = f.position_id
   AND pos.telegram_id = f.telegram_id
   AND pos.wallet_id = f.wallet_id
  LEFT JOIN sniper.live_orders o
    ON o.id = f.order_id
   AND o.telegram_id = f.telegram_id
   AND o.wallet_id = f.wallet_id
  LEFT JOIN sniper.live_orders_archive a
    ON a.id = f.order_id
   AND a.telegram_id = f.telegram_id
   AND a.wallet_id = f.wallet_id
   AND o.id IS NULL
  LEFT JOIN sniper.wallet_transactions wt
    ON wt.wallet_id = f.wallet_id
   AND wt.telegram_id = f.telegram_id
   AND wt.signature = coalesce(o.signature, a.signature)
   AND wt.accounting_status = 'confirmed'
  WHERE f.position_id = p_position_id;

  v_complete :=
    v_fill_count = v_matched_count
    AND v_buy_count > 0
    AND v_sell_count > 0
    AND v_quote_count = 0;

  UPDATE sniper.positions p
     SET wallet_cash_fill_count = v_fill_count,
         wallet_cash_matched_count = v_matched_count,
         wallet_cash_buy_count = v_buy_count,
         wallet_cash_sell_count = v_sell_count,
         wallet_cash_quote_count = v_quote_count,
         wallet_cash_reconciled = v_complete,
         wallet_cash_buy_debit_sol = CASE WHEN v_complete THEN v_buy_debit_sol ELSE NULL END,
         wallet_cash_sell_credit_sol = CASE WHEN v_complete THEN v_sell_credit_sol ELSE NULL END,
         wallet_cash_net_sol = CASE WHEN v_complete THEN v_net_sol ELSE NULL END,
         wallet_cash_pnl_pct = CASE
           WHEN v_complete AND v_buy_debit_sol > 0
             THEN v_net_sol / v_buy_debit_sol * 100
           ELSE NULL
         END,
         wallet_cash_reconciled_at = pg_catalog.now()
   WHERE p.id = p_position_id;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_position_cash_reconciliation_refresh(uuid)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_position_cash_reconciliation_refresh(uuid)
  TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_position_cash_reconciliation_lock_signature(
  p_wallet_id uuid,
  p_signature text
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
  IF p_wallet_id IS NULL OR p_signature IS NULL OR p_signature = '' THEN
    RETURN;
  END IF;
  PERFORM pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended(p_wallet_id::text || ':' || p_signature, 0)
  );
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_position_cash_reconciliation_lock_signature(uuid, text)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_position_cash_reconciliation_lock_signature(uuid, text)
  TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_position_cash_reconciliation_fill_trigger()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_signature text;
BEGIN
  IF TG_OP = 'DELETE' THEN
    SELECT coalesce(
      (SELECT o.signature FROM sniper.live_orders o
        WHERE o.id = OLD.order_id AND o.telegram_id = OLD.telegram_id AND o.wallet_id = OLD.wallet_id),
      (SELECT a.signature FROM sniper.live_orders_archive a
        WHERE a.id = OLD.order_id AND a.telegram_id = OLD.telegram_id AND a.wallet_id = OLD.wallet_id)
    ) INTO v_signature;
    PERFORM public.sniper_position_cash_reconciliation_lock_signature(OLD.wallet_id, v_signature);
    PERFORM public.sniper_position_cash_reconciliation_refresh(OLD.position_id);
    RETURN OLD;
  END IF;

  IF TG_OP = 'UPDATE'
     AND (OLD.position_id IS DISTINCT FROM NEW.position_id
       OR OLD.order_id IS DISTINCT FROM NEW.order_id
       OR OLD.wallet_id IS DISTINCT FROM NEW.wallet_id
       OR OLD.telegram_id IS DISTINCT FROM NEW.telegram_id) THEN
    SELECT coalesce(
      (SELECT o.signature FROM sniper.live_orders o
        WHERE o.id = OLD.order_id AND o.telegram_id = OLD.telegram_id AND o.wallet_id = OLD.wallet_id),
      (SELECT a.signature FROM sniper.live_orders_archive a
        WHERE a.id = OLD.order_id AND a.telegram_id = OLD.telegram_id AND a.wallet_id = OLD.wallet_id)
    ) INTO v_signature;
    PERFORM public.sniper_position_cash_reconciliation_lock_signature(OLD.wallet_id, v_signature);
    PERFORM public.sniper_position_cash_reconciliation_refresh(OLD.position_id);
  END IF;

  SELECT coalesce(
    (SELECT o.signature FROM sniper.live_orders o
      WHERE o.id = NEW.order_id AND o.telegram_id = NEW.telegram_id AND o.wallet_id = NEW.wallet_id),
    (SELECT a.signature FROM sniper.live_orders_archive a
      WHERE a.id = NEW.order_id AND a.telegram_id = NEW.telegram_id AND a.wallet_id = NEW.wallet_id)
  ) INTO v_signature;
  PERFORM public.sniper_position_cash_reconciliation_lock_signature(NEW.wallet_id, v_signature);
  PERFORM public.sniper_position_cash_reconciliation_refresh(NEW.position_id);
  RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_position_cash_reconciliation_order_trigger()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_order_id uuid;
  v_position_id uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN
    v_order_id := OLD.id;
    PERFORM public.sniper_position_cash_reconciliation_lock_signature(OLD.wallet_id, OLD.signature);
  ELSE
    v_order_id := NEW.id;
    IF TG_OP = 'UPDATE' AND (
      OLD.wallet_id IS DISTINCT FROM NEW.wallet_id
      OR OLD.telegram_id IS DISTINCT FROM NEW.telegram_id
      OR OLD.signature IS DISTINCT FROM NEW.signature
    ) THEN
      PERFORM public.sniper_position_cash_reconciliation_lock_signature(OLD.wallet_id, OLD.signature);
    END IF;
    PERFORM public.sniper_position_cash_reconciliation_lock_signature(NEW.wallet_id, NEW.signature);
  END IF;

  FOR v_position_id IN
    SELECT DISTINCT f.position_id
    FROM sniper.live_order_fills f
    JOIN sniper.positions p
      ON p.id = f.position_id
     AND p.telegram_id = f.telegram_id
     AND p.wallet_id = f.wallet_id
    WHERE f.order_id = v_order_id
  LOOP
    PERFORM public.sniper_position_cash_reconciliation_refresh(v_position_id);
  END LOOP;

  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_position_cash_reconciliation_wallet_tx_trigger()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
DECLARE
  v_position_id uuid;
BEGIN
  IF TG_OP = 'DELETE'
     OR (TG_OP = 'UPDATE' AND (
       OLD.wallet_id IS DISTINCT FROM NEW.wallet_id
       OR OLD.telegram_id IS DISTINCT FROM NEW.telegram_id
       OR OLD.signature IS DISTINCT FROM NEW.signature
     )) THEN
    PERFORM public.sniper_position_cash_reconciliation_lock_signature(OLD.wallet_id, OLD.signature);
    FOR v_position_id IN
      SELECT DISTINCT f.position_id
      FROM sniper.live_order_fills f
      JOIN sniper.positions p
        ON p.id = f.position_id
       AND p.telegram_id = f.telegram_id
       AND p.wallet_id = f.wallet_id
      LEFT JOIN sniper.live_orders o
        ON o.id = f.order_id
       AND o.telegram_id = f.telegram_id
       AND o.wallet_id = f.wallet_id
      LEFT JOIN sniper.live_orders_archive a
        ON a.id = f.order_id
       AND a.telegram_id = f.telegram_id
       AND a.wallet_id = f.wallet_id
       AND o.id IS NULL
      WHERE f.wallet_id = OLD.wallet_id
        AND f.telegram_id = OLD.telegram_id
        AND coalesce(o.signature, a.signature) = OLD.signature
    LOOP
      PERFORM public.sniper_position_cash_reconciliation_refresh(v_position_id);
    END LOOP;
  END IF;

  IF TG_OP <> 'DELETE' THEN
    PERFORM public.sniper_position_cash_reconciliation_lock_signature(NEW.wallet_id, NEW.signature);
    FOR v_position_id IN
      SELECT DISTINCT f.position_id
      FROM sniper.live_order_fills f
      JOIN sniper.positions p
        ON p.id = f.position_id
       AND p.telegram_id = f.telegram_id
       AND p.wallet_id = f.wallet_id
      LEFT JOIN sniper.live_orders o
        ON o.id = f.order_id
       AND o.telegram_id = f.telegram_id
       AND o.wallet_id = f.wallet_id
      LEFT JOIN sniper.live_orders_archive a
        ON a.id = f.order_id
       AND a.telegram_id = f.telegram_id
       AND a.wallet_id = f.wallet_id
       AND o.id IS NULL
      WHERE f.wallet_id = NEW.wallet_id
        AND f.telegram_id = NEW.telegram_id
        AND coalesce(o.signature, a.signature) = NEW.signature
    LOOP
      PERFORM public.sniper_position_cash_reconciliation_refresh(v_position_id);
    END LOOP;
  END IF;

  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_position_cash_reconciliation_fill_trigger()
  FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_position_cash_reconciliation_order_trigger()
  FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_position_cash_reconciliation_wallet_tx_trigger()
  FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS sniper_position_cash_reconciliation_fill
  ON sniper.live_order_fills;
CREATE TRIGGER sniper_position_cash_reconciliation_fill
  AFTER INSERT OR UPDATE OR DELETE ON sniper.live_order_fills
  FOR EACH ROW
  EXECUTE FUNCTION public.sniper_position_cash_reconciliation_fill_trigger();

DROP TRIGGER IF EXISTS sniper_position_cash_reconciliation_live_order
  ON sniper.live_orders;
CREATE TRIGGER sniper_position_cash_reconciliation_live_order
  AFTER INSERT OR UPDATE OF signature, wallet_id, telegram_id OR DELETE ON sniper.live_orders
  FOR EACH ROW
  EXECUTE FUNCTION public.sniper_position_cash_reconciliation_order_trigger();

DROP TRIGGER IF EXISTS sniper_position_cash_reconciliation_archived_order
  ON sniper.live_orders_archive;
CREATE TRIGGER sniper_position_cash_reconciliation_archived_order
  AFTER INSERT OR UPDATE OF signature, wallet_id, telegram_id OR DELETE ON sniper.live_orders_archive
  FOR EACH ROW
  EXECUTE FUNCTION public.sniper_position_cash_reconciliation_order_trigger();

DROP TRIGGER IF EXISTS sniper_position_cash_reconciliation_wallet_tx
  ON sniper.wallet_transactions;
CREATE TRIGGER sniper_position_cash_reconciliation_wallet_tx
  AFTER INSERT OR UPDATE OF wallet_id, telegram_id, signature, net_lamports, accounting_status OR DELETE
  ON sniper.wallet_transactions
  FOR EACH ROW
  EXECUTE FUNCTION public.sniper_position_cash_reconciliation_wallet_tx_trigger();

-- Persist display metadata that the old History RPC enriched at read time.
-- Refresh it only on writes; History itself remains a table projection.
CREATE OR REPLACE FUNCTION public.sniper_position_history_metadata_refresh(p_position_id uuid)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $history_metadata$
BEGIN
  UPDATE sniper.positions p
     SET history_token_name = (
           SELECT coalesce(l.token_name, l.token_symbol) FROM sniper.launches l
           WHERE l.mint = p.mint ORDER BY l.event_at DESC NULLS LAST LIMIT 1
         ),
         history_token_symbol = (
           SELECT l.token_symbol FROM sniper.launches l
           WHERE l.mint = p.mint ORDER BY l.event_at DESC NULLS LAST LIMIT 1
         ),
         history_entry_strategy = CASE
           WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
           WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
           WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
           WHEN EXISTS (SELECT 1 FROM sniper.dex_entry_orders dr
                        WHERE dr.order_id = p.entry_order_id AND dr.telegram_id = p.telegram_id) THEN 'dex'
           ELSE NULL
         END,
         history_dex_idle_exit_seconds = CASE
           WHEN EXISTS (SELECT 1 FROM sniper.dex_entry_orders dr
                        WHERE dr.order_id = p.entry_order_id AND dr.telegram_id = p.telegram_id)
           THEN coalesce((SELECT ds.idle_exit_seconds
                          FROM sniper.dex_live_settings ds WHERE ds.telegram_id = p.telegram_id), 60)
           ELSE NULL
         END
   WHERE p.id = p_position_id;
END;
$history_metadata$;

REVOKE ALL ON FUNCTION public.sniper_position_history_metadata_refresh(uuid)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_position_history_metadata_refresh(uuid) TO service_role;

CREATE OR REPLACE FUNCTION public.sniper_position_history_metadata_position_trigger()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
BEGIN
  PERFORM public.sniper_position_history_metadata_refresh(NEW.id);
  RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_position_history_metadata_dex_trigger()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_order_id uuid;
  v_telegram_id bigint;
  v_position_id uuid;
BEGIN
  IF TG_OP = 'UPDATE' AND (
       OLD.order_id IS DISTINCT FROM NEW.order_id
       OR OLD.telegram_id IS DISTINCT FROM NEW.telegram_id
     ) THEN
    FOR v_position_id IN
      SELECT p.id FROM sniper.positions p
      WHERE p.entry_order_id = OLD.order_id AND p.telegram_id = OLD.telegram_id
    LOOP
      PERFORM public.sniper_position_history_metadata_refresh(v_position_id);
    END LOOP;
  END IF;
  IF TG_OP = 'DELETE' THEN
    v_order_id := OLD.order_id; v_telegram_id := OLD.telegram_id;
  ELSE
    v_order_id := NEW.order_id; v_telegram_id := NEW.telegram_id;
  END IF;
  FOR v_position_id IN
    SELECT p.id FROM sniper.positions p
    WHERE p.entry_order_id = v_order_id AND p.telegram_id = v_telegram_id
  LOOP
    PERFORM public.sniper_position_history_metadata_refresh(v_position_id);
  END LOOP;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION public.sniper_position_history_metadata_launch_trigger()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
AS $function$
DECLARE
  v_mint text;
  v_position_id uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN v_mint := OLD.mint; ELSE v_mint := NEW.mint; END IF;
  FOR v_position_id IN SELECT p.id FROM sniper.positions p WHERE p.mint = v_mint
  LOOP
    PERFORM public.sniper_position_history_metadata_refresh(v_position_id);
  END LOOP;
  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$function$;

REVOKE ALL ON FUNCTION public.sniper_position_history_metadata_position_trigger()
  FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_position_history_metadata_dex_trigger()
  FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.sniper_position_history_metadata_launch_trigger()
  FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS sniper_position_history_metadata_position ON sniper.positions;
CREATE TRIGGER sniper_position_history_metadata_position
  AFTER INSERT OR UPDATE OF status, mint, entry_order_id, source_attribution ON sniper.positions
  FOR EACH ROW EXECUTE FUNCTION public.sniper_position_history_metadata_position_trigger();

DROP TRIGGER IF EXISTS sniper_position_history_metadata_dex_entry ON sniper.dex_entry_orders;
CREATE TRIGGER sniper_position_history_metadata_dex_entry
  AFTER INSERT OR UPDATE OR DELETE ON sniper.dex_entry_orders
  FOR EACH ROW EXECUTE FUNCTION public.sniper_position_history_metadata_dex_trigger();

DROP TRIGGER IF EXISTS sniper_position_history_metadata_launch ON sniper.launches;
CREATE TRIGGER sniper_position_history_metadata_launch
  AFTER INSERT OR UPDATE OF token_name, token_symbol OR DELETE ON sniper.launches
  FOR EACH ROW EXECUTE FUNCTION public.sniper_position_history_metadata_launch_trigger();

-- One-time backfill: calculate once during migration, not during Dashboard or
-- History reads. All positions are included so older closed trades remain exact.
WITH cash AS (
  SELECT
    f.position_id,
    count(*)::bigint AS fill_count,
    count(wt.net_lamports)::bigint AS matched_count,
    count(*) FILTER (WHERE f.side = 'buy')::bigint AS buy_count,
    count(*) FILTER (WHERE f.side = 'sell')::bigint AS sell_count,
    count(*) FILTER (WHERE f.quote_mint IS NOT NULL)::bigint AS quote_count,
    coalesce(sum(-wt.net_lamports::numeric) FILTER (WHERE f.side = 'buy'), 0) / 1000000000 AS buy_debit_sol,
    coalesce(sum(wt.net_lamports::numeric) FILTER (WHERE f.side = 'sell'), 0) / 1000000000 AS sell_credit_sol,
    coalesce(sum(wt.net_lamports::numeric), 0) / 1000000000 AS net_sol
  FROM sniper.live_order_fills f
  JOIN sniper.positions pos
    ON pos.id = f.position_id
   AND pos.telegram_id = f.telegram_id
   AND pos.wallet_id = f.wallet_id
  LEFT JOIN sniper.live_orders o
    ON o.id = f.order_id
   AND o.telegram_id = f.telegram_id
   AND o.wallet_id = f.wallet_id
  LEFT JOIN sniper.live_orders_archive a
    ON a.id = f.order_id
   AND a.telegram_id = f.telegram_id
   AND a.wallet_id = f.wallet_id
   AND o.id IS NULL
  LEFT JOIN sniper.wallet_transactions wt
    ON wt.wallet_id = f.wallet_id
   AND wt.telegram_id = f.telegram_id
   AND wt.signature = coalesce(o.signature, a.signature)
   AND wt.accounting_status = 'confirmed'
  GROUP BY f.position_id
),
calculated AS (
  SELECT *,
    fill_count = matched_count
      AND buy_count > 0
      AND sell_count > 0
      AND quote_count = 0 AS complete
  FROM cash
)
UPDATE sniper.positions p
   SET wallet_cash_fill_count = c.fill_count,
       wallet_cash_matched_count = c.matched_count,
       wallet_cash_buy_count = c.buy_count,
       wallet_cash_sell_count = c.sell_count,
       wallet_cash_quote_count = c.quote_count,
       wallet_cash_reconciled = c.complete,
       wallet_cash_buy_debit_sol = CASE WHEN c.complete THEN c.buy_debit_sol ELSE NULL END,
       wallet_cash_sell_credit_sol = CASE WHEN c.complete THEN c.sell_credit_sol ELSE NULL END,
       wallet_cash_net_sol = CASE WHEN c.complete THEN c.net_sol ELSE NULL END,
       wallet_cash_pnl_pct = CASE
         WHEN c.complete AND c.buy_debit_sol > 0
           THEN c.net_sol / c.buy_debit_sol * 100
         ELSE NULL
       END,
       wallet_cash_reconciled_at = pg_catalog.now()
  FROM calculated c
 WHERE p.id = c.position_id;

UPDATE sniper.positions
   SET wallet_cash_reconciled_at = pg_catalog.now()
 WHERE wallet_cash_reconciled_at IS NULL;

DO $history_metadata_backfill$
DECLARE
  v_position_id uuid;
BEGIN
  FOR v_position_id IN SELECT id FROM sniper.positions LOOP
    PERFORM public.sniper_position_history_metadata_refresh(v_position_id);
  END LOOP;
END;
$history_metadata_backfill$;

-- Replace only the repeated wallet-cash CTE and its consumers in the existing
-- snapshot. Quote-receipt accounting and all other snapshot fields stay intact.
DO $dashboard_cash_materialization$
DECLARE
  v_definition text;
  v_start integer;
  v_end integer;
  v_old text;
BEGIN
  SELECT pg_catalog.pg_get_functiondef(
    'public.sniper_live_dashboard_snapshot(bigint)'::regprocedure
  ) INTO v_definition;

  v_start := pg_catalog.strpos(v_definition, 'closed_wallet_flow AS MATERIALIZED (');
  v_end := pg_catalog.strpos(v_definition, 'quote_receipt_rows AS MATERIALIZED (');
  IF v_start = 0 OR v_end = 0 OR v_end <= v_start THEN
    RAISE EXCEPTION 'dashboard_cash_cte_anchor_missing';
  END IF;
  v_definition :=
    pg_catalog.substr(v_definition, 1, v_start - 1)
    || pg_catalog.substr(v_definition, v_end);

  v_old := $old$
      'cashReconciledCount', count(*) FILTER (WHERE cf.complete AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL),
      'cashPnlSol', coalesce(sum(cf.net_sol) FILTER (WHERE cf.complete AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
      'cashBuyDebitSol', coalesce(sum(cf.buy_debit_sol) FILTER (WHERE cf.complete AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_cash_stats_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
      'cashReconciledCount', count(*) FILTER (WHERE p.wallet_cash_reconciled IS TRUE AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL),
      'cashPnlSol', coalesce(sum(p.wallet_cash_net_sol) FILTER (WHERE p.wallet_cash_reconciled IS TRUE AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
      'cashBuyDebitSol', coalesce(sum(p.wallet_cash_buy_debit_sol) FILTER (WHERE p.wallet_cash_reconciled IS TRUE AND p.quote_valuation_pending IS NOT TRUE AND p.net_pnl_sol IS NOT NULL), 0),
$new$);

  v_old := $old$
      'walletCashReconciled', CASE WHEN p.status='closed' THEN coalesce(cf.complete,false) ELSE NULL END,
      'walletBuyDebitSol', CASE WHEN cf.complete THEN cf.buy_debit_sol ELSE NULL END,
      'walletSellCreditSol', CASE WHEN cf.complete THEN cf.sell_credit_sol ELSE NULL END,
      'walletPnlSol', CASE WHEN cf.complete THEN cf.net_sol ELSE NULL END,
      'walletPnlPct', CASE WHEN cf.complete AND cf.buy_debit_sol>0 THEN cf.net_sol/cf.buy_debit_sol*100 ELSE NULL END,
      'walletCashFillCount', cf.fill_count, 'walletCashMatchedCount', cf.matched_count,
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_cash_position_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, $new$
      'walletCashReconciled', CASE WHEN p.status='closed' THEN p.wallet_cash_reconciled ELSE NULL END,
      'walletBuyDebitSol', CASE WHEN p.status='closed' THEN p.wallet_cash_buy_debit_sol ELSE NULL END,
      'walletSellCreditSol', CASE WHEN p.status='closed' THEN p.wallet_cash_sell_credit_sol ELSE NULL END,
      'walletPnlSol', CASE WHEN p.status='closed' THEN p.wallet_cash_net_sol ELSE NULL END,
      'walletPnlPct', CASE WHEN p.status='closed' THEN p.wallet_cash_pnl_pct ELSE NULL END,
      'walletCashFillCount', CASE WHEN p.status='closed' THEN p.wallet_cash_fill_count ELSE NULL END,
      'walletCashMatchedCount', CASE WHEN p.status='closed' THEN p.wallet_cash_matched_count ELSE NULL END,
$new$);

  v_old := $old$
    LEFT JOIN cash_flow cf ON cf.position_id = p.id
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_closed_stats_cash_join_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, '');

  v_old := $old$
    LEFT JOIN cash_flow cf ON cf.position_id=p.id
$old$;
  IF pg_catalog.strpos(v_definition, v_old) = 0 THEN
    RAISE EXCEPTION 'dashboard_positions_cash_join_anchor_missing';
  END IF;
  v_definition := pg_catalog.replace(v_definition, v_old, '');

  IF pg_catalog.strpos(v_definition, 'closed_wallet_flow') > 0
     OR pg_catalog.strpos(v_definition, 'cash_flow cf') > 0 THEN
    RAISE EXCEPTION 'dashboard_cash_references_remain';
  END IF;

  EXECUTE v_definition;
END;
$dashboard_cash_materialization$;

-- History is deliberately a projection from positions only. It retains the
-- existing keyset cursor and response contract; no live ledger reads occur.
CREATE OR REPLACE FUNCTION public.sniper_live_dashboard_history(
  p_telegram_id bigint,
  p_limit integer DEFAULT 30,
  p_before_closed_at timestamptz DEFAULT NULL,
  p_before_id text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE sql
SECURITY DEFINER
SET search_path TO ''
AS $history$
WITH wallet AS (
  SELECT w.id FROM sniper.wallets w
  WHERE w.telegram_id = p_telegram_id AND w.chain = 'solana' AND w.status = 'active'
  ORDER BY w.created_at DESC LIMIT 1
),
page_rows AS MATERIALIZED (
  SELECT p.*,
         coalesce(p.closed_at, p.opened_at) AS sort_at
  FROM sniper.positions p
  JOIN wallet w ON w.id = p.wallet_id
  WHERE p.telegram_id = p_telegram_id
    AND p.status = 'closed'
    AND (
      p_before_closed_at IS NULL
      OR coalesce(p.closed_at, p.opened_at) < p_before_closed_at
      OR (
        coalesce(p.closed_at, p.opened_at) = p_before_closed_at
        AND p_before_id IS NOT NULL
        AND p.id::text < p_before_id
      )
    )
  ORDER BY coalesce(p.closed_at, p.opened_at) DESC, p.id::text DESC
  LIMIT (LEAST(GREATEST(coalesce(p_limit, 30), 1), 100) + 1)
),
page_items AS (
  SELECT
    p.sort_at,
    p.id,
    pg_catalog.jsonb_build_object(
      'id', p.id,
      'mint', p.mint,
      'symbol', coalesce(p.token_symbol, p.history_token_symbol, ''),
      'name', coalesce(p.history_token_name, p.token_symbol, p.mint),
      'status', p.status,
      'entryPrice', p.entry_price,
      'sourceAttribution', coalesce(p.source_attribution, '{}'::jsonb),
      'entryStrategy', coalesce(p.history_entry_strategy, CASE
        WHEN p.source_attribution ->> 'execution_route' = 'jupiter' THEN 'dex'
        WHEN p.source_attribution ->> 'execution_route' = 'pump' THEN 'pump'
        WHEN p.source_attribution ->> 'execution_route' = 'boost_listing' THEN 'boost_listing'
        ELSE NULL
      END),
      'lastMovementAt', p.last_movement_at,
      'dexIdleExitSeconds', p.history_dex_idle_exit_seconds,
      'quantity', p.quantity,
      'investedSol', p.invested_sol,
      'initialInvestedSol', p.initial_invested_sol,
      'realizedProceedsSol', p.realized_proceeds_sol,
      'expectedExitSol', p.expected_exit_sol,
      'lastMarkPrice', p.last_mark_price,
      'grossPnlSol', p.gross_pnl_sol,
      'totalFeesSol', p.total_fees_sol,
      'netPnlSol', p.net_pnl_sol,
      'netPnlPct', p.net_pnl_pct,
      'quoteValuationPending', p.quote_valuation_pending,
      'walletCashReconciled', p.wallet_cash_reconciled,
      'walletBuyDebitSol', p.wallet_cash_buy_debit_sol,
      'walletSellCreditSol', p.wallet_cash_sell_credit_sol,
      'walletPnlSol', p.wallet_cash_net_sol,
      'walletPnlPct', p.wallet_cash_pnl_pct,
      'walletCashFillCount', p.wallet_cash_fill_count,
      'walletCashMatchedCount', p.wallet_cash_matched_count,
      'openedAt', p.opened_at,
      'closedAt', p.closed_at,
      'lastMarkAt', p.last_mark_at
    ) AS item
  FROM page_rows p
  ORDER BY p.sort_at DESC, p.id::text DESC
  LIMIT LEAST(GREATEST(coalesce(p_limit, 30), 1), 100)
),
last_item AS (
  SELECT sort_at, id
  FROM page_items
  ORDER BY sort_at ASC, id::text ASC
  LIMIT 1
),
page_meta AS (
  SELECT EXISTS (
    SELECT 1
    FROM page_rows
    OFFSET LEAST(GREATEST(coalesce(p_limit, 30), 1), 100)
  ) AS has_more
)
SELECT pg_catalog.jsonb_build_object(
  'items', coalesce((
    SELECT pg_catalog.jsonb_agg(item ORDER BY sort_at DESC, id::text DESC)
    FROM page_items
  ), '[]'::jsonb),
  'hasMore', page_meta.has_more,
  'nextCursor', CASE WHEN page_meta.has_more THEN (
    SELECT pg_catalog.jsonb_build_object('closedAt', last_item.sort_at, 'id', last_item.id::text)
    FROM last_item
  ) ELSE NULL END
)
FROM page_meta;
$history$;

REVOKE ALL ON FUNCTION public.sniper_live_dashboard_history(bigint, integer, timestamptz, text)
  FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.sniper_live_dashboard_history(bigint, integer, timestamptz, text)
  TO service_role;

NOTIFY pgrst, 'reload schema';
