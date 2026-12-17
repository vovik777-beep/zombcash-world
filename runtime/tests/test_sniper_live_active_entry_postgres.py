"""Optional standalone PostgreSQL test of Live-only status and entry filters."""
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import pglast
    from pgserver._commands import POSTGRES_BIN_PATH
except ImportError:
    POSTGRES_BIN_PATH = None

MIGRATION_DIR = Path(__file__).resolve().parents[1] / "supabase/migrations"
MIGRATION = MIGRATION_DIR / "20261218020000_sniper_live_active_exit_and_entry_quality.sql"
OLD_HEALTH = MIGRATION_DIR / "20261217052000_sniper_health_support_momentum_entry.sql"
HEALTH = MIGRATION_DIR / "20261218021000_sniper_live_health_first_buy_contract.sql"


@unittest.skipIf(POSTGRES_BIN_PATH is None, "optional PostgreSQL integration")
class LiveActiveEntryPostgresTests(unittest.TestCase):
    def test_active_only_and_configured_distinct_buyers(self):
        sql = """
          CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role; CREATE SCHEMA sniper;
          CREATE TABLE sniper.positions(id int,telegram_id bigint,wallet_id int,mint text,quantity numeric,status text);
          CREATE TABLE sniper.user_settings(telegram_id bigint,mode text,enabled bool,live_armed bool,
             live_confirmed_at timestamptz,max_trade_sol numeric,max_slippage_bps int,require_socials bool,
             min_buy_count int,buy_window_seconds int,max_open_positions int,creator_policy text);
          CREATE TABLE sniper.wallets(id int,telegram_id bigint,status text,custody_mode text,vault_secret_id text);
          CREATE TABLE sniper.launches(mint text,creator text,received_at timestamptz,event_at timestamptz);
          CREATE TABLE sniper.token_trades(id int,mint text,side text,price_sol numeric,sol_amount numeric,
             trader text,event_at timestamptz,received_at timestamptz);
          CREATE TABLE sniper.token_social_status(mint text,has_socials bool);
          CREATE TABLE sniper.live_orders(id int,telegram_id bigint,mint text,side text,status text);
          CREATE TABLE sniper.live_order_fills(order_id int);
          CREATE FUNCTION public.sniper_live_open_positions_v2()
          RETURNS TABLE(position_id int,telegram_id bigint,wallet_id int,mint text,quantity numeric)
          LANGUAGE sql AS $f$ SELECT id,telegram_id,wallet_id,mint,quantity FROM sniper.positions
            WHERE status IN ('open','parked') $f$;
        -- Simulate the real production readiness wrapper and its legacy result.
          CREATE FUNCTION public.sniper_live_engine_health_legacy() RETURNS jsonb
          LANGUAGE sql AS $f$ SELECT '{"ready":false,"checks":{"fill_ledger":true,"entry_buy_count_filter":false,"entry_social_filter":true}}'::jsonb $f$;
          CREATE FUNCTION public.sniper_paper_engine_process(text) RETURNS jsonb
          LANGUAGE sql AS $f$ SELECT '{}'::jsonb /* min_buy_count require_socials */ $f$;
        """ + OLD_HEALTH.read_text() + MIGRATION.read_text() + """
          DO $t$ BEGIN
            IF (public.sniper_live_engine_health()->'checks'->>'entry_buy_count_filter')::bool THEN
              RAISE EXCEPTION 'old momentum-only gate must reproduce the production lock';
            END IF;
          END $t$;
        """ + HEALTH.read_text() + """
          DO $t$ BEGIN
            IF NOT (public.sniper_live_engine_health()->>'ready')::bool THEN
              RAISE EXCEPTION 'first-buy contract must pass updated readiness';
            END IF;
          END $t$;
          INSERT INTO sniper.positions SELECT i,9,9,'old'||i,1,CASE WHEN i<=4 THEN 'open' ELSE 'parked' END FROM generate_series(1,16) i;
          INSERT INTO sniper.user_settings VALUES(7,'live',true,true,now(),0.005,300,false,2,120,4,'any');
          INSERT INTO sniper.wallets VALUES(7,7,'active','managed','fixture');
          INSERT INTO sniper.launches VALUES('new','creator',now(),now()-interval '2 seconds');
          INSERT INTO sniper.token_trades VALUES
             (1,'new','buy',0.01,0.002,'buyer1',now()-interval '2 seconds',now()-interval '2 seconds'),
             (2,'new','buy',0.011,0.002,'buyer1',now()-interval '1 second',now()-interval '1 second'),
             (3,'new','buy',0.011,0.002,'creator',now()-interval '1 second',now()-interval '1 second'),
             (4,'new','buy',0.011,0.002,'stale-buyer',now()-interval '30 seconds',now()-interval '30 seconds'),
             (5,'new','sell',0.011,0.002,'seller',now()-interval '1 second',now()-interval '1 second');
          -- The older external buy would become the first candidate event, so
          -- remove it from this fixture and test delayed evidence separately.
          DELETE FROM sniper.token_trades WHERE id=4;
          DO $t$
          BEGIN
            IF jsonb_array_length(public.sniper_live_auto_exit_positions())<>4 OR
              (SELECT count(*) FROM public.sniper_live_open_positions_v2())<>16 THEN
              RAISE EXCEPTION 'automatic snapshot must retain 4 and manual snapshot all 16';
            END IF;
            IF EXISTS(SELECT 1 FROM public.sniper_live_entry_candidates()) THEN
              RAISE EXCEPTION 'duplicate buyer and creator must not qualify as two buyers';
            END IF;
            UPDATE sniper.user_settings SET min_buy_count=1 WHERE telegram_id=7;
            IF (SELECT count(*) FROM public.sniper_live_entry_candidates())<>1 THEN
              RAISE EXCEPTION 'existing single-buyer strategy changed';
            END IF;
            UPDATE sniper.user_settings SET min_buy_count=2 WHERE telegram_id=7;
            INSERT INTO sniper.token_trades VALUES(6,'new','buy',0.011,0.002,'buyer2',now()-interval '1 second',now()+interval '9 seconds');
            IF EXISTS(SELECT 1 FROM public.sniper_live_entry_candidates()) THEN
              RAISE EXCEPTION 'future/delayed evidence must not qualify';
            END IF;
            UPDATE sniper.token_trades SET received_at=now() WHERE id=6;
            IF (SELECT count(*) FROM public.sniper_live_entry_candidates())<>1 THEN
              RAISE EXCEPTION 'qualified distinct buyer must allow entry';
            END IF;
            INSERT INTO sniper.live_orders VALUES(42,7,'new','buy','failed');
            IF EXISTS(SELECT 1 FROM public.sniper_live_entry_candidates()) THEN
              RAISE EXCEPTION 'terminal first-buy order must not repeat';
            END IF;
            DELETE FROM sniper.live_orders WHERE id=42;
            INSERT INTO sniper.positions SELECT 100+i,7,7,'active'||i,1,'open' FROM generate_series(1,4) i;
            IF EXISTS(SELECT 1 FROM public.sniper_live_entry_candidates()) THEN
              RAISE EXCEPTION 'four-position capacity must still block entry';
            END IF;
            IF has_function_privilege('anon','public.sniper_live_auto_exit_positions()','EXECUTE')
              OR NOT has_function_privilege('service_role','public.sniper_live_entry_candidates()','EXECUTE') THEN
              RAISE EXCEPTION 'incorrect function privileges';
            END IF;
          END $t$;
          -- Preserve unrelated failures even when the entry contract is correct.
          CREATE OR REPLACE FUNCTION public.sniper_live_engine_health_legacy() RETURNS jsonb
          LANGUAGE sql AS $f$ SELECT '{"ready":false,"checks":{"fill_ledger":false,"entry_buy_count_filter":false,"entry_social_filter":true}}'::jsonb $f$;
          DO $t$ BEGIN
            IF (public.sniper_live_engine_health()->>'ready')::bool THEN
              RAISE EXCEPTION 'unrelated legacy health failure must continue to block entry';
            END IF;
            IF NOT (public.sniper_live_engine_health()->'checks'->>'entry_buy_count_filter')::bool THEN
              RAISE EXCEPTION 'valid first-buy check lost';
            END IF;
          END $t$;
          -- An empty/stub entry strategy must still fail its own contract.
          DROP FUNCTION public.sniper_live_entry_candidates();
          CREATE FUNCTION public.sniper_live_entry_candidates() RETURNS jsonb
          LANGUAGE sql AS $f$ SELECT '[]'::jsonb $f$;
          DO $t$ BEGIN
            IF (public.sniper_live_engine_health()->'checks'->>'entry_buy_count_filter')::bool THEN
              RAISE EXCEPTION 'unsupported entry function must fail the contract check';
            END IF;
          END $t$;
          SELECT 'LIVE_SQL_OK';
        """
        commands = ";\n\n".join("\n".join(line for line in stmt.splitlines() if line.strip())
                                  for stmt in pglast.split(sql))+";\n\n"
        with tempfile.TemporaryDirectory() as data:
            subprocess.run([str(POSTGRES_BIN_PATH/"initdb"),"-D",data,"-A","trust","--no-locale"],
                           check=True,capture_output=True,text=True,timeout=60)
            result=subprocess.run([str(POSTGRES_BIN_PATH/"postgres"),"--single","-j","-D",data,"postgres"],
                                  input=commands,capture_output=True,text=True,timeout=60)
            output=result.stdout+result.stderr
            self.assertEqual(result.returncode,0,output)
            self.assertNotIn("ERROR:",output,output)
            self.assertNotIn("FATAL:",output,output)
            self.assertIn('= "LIVE_SQL_OK"',output,output)
