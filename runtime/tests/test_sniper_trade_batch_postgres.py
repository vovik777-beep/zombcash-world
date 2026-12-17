"""Real PostgreSQL integration using a local, socket-free standalone backend.

Uses the migration and token_trades table with an instrumented Paper hook to
observe ordered calls. Install pgserver and pglast to run this test.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import pglast
    from pgserver._commands import POSTGRES_BIN_PATH
except ImportError:
    POSTGRES_BIN_PATH = None

MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"


@unittest.skipIf(POSTGRES_BIN_PATH is None, "optional pgserver/pglast integration")
class TradeBatchPostgresTests(unittest.TestCase):
    def test_order_duplicates_invalid_permissions_and_rollback(self):
        table = (MIGRATIONS / "20261127135541_sniper_first_minute_trades.sql").read_text().split(
            "create or replace function public.sniper_trade_upsert")[0]
        migration = (MIGRATIONS / "20261218010000_sniper_trade_batch_ingest.sql").read_text()
        sql = """
            CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role; CREATE SCHEMA sniper;
        """ + table + """
            ALTER TABLE sniper.token_trades ADD COLUMN source text;
            CREATE TABLE public.paper_calls (id bigint GENERATED ALWAYS AS IDENTITY, trade_count bigint, evaluated_at timestamptz);
            CREATE FUNCTION public.sniper_paper_engine_process(p_mint text) RETURNS void
            LANGUAGE plpgsql AS $f$
            DECLARE v_now timestamptz := pg_catalog.now();
            BEGIN
              IF EXISTS (SELECT 1 FROM sniper.token_trades WHERE signature='explode') THEN
                RAISE EXCEPTION 'unexpected_paper_failure';
              END IF;
              INSERT INTO public.paper_calls(trade_count,evaluated_at)
                SELECT count(*), v_now FROM sniper.token_trades;
            END $f$;
        """ + migration + """
            CREATE FUNCTION fixture_event(sig text) RETURNS jsonb LANGUAGE sql AS $f$
              SELECT jsonb_build_object('mint','11111111111111111111111111111111',
                'signature',sig,'side','buy','solAmount','.01','tokenAmount','1','source','pumpdev');
            $f$;
            DO $test$
            DECLARE r jsonb;
            BEGIN
              IF public.sniper_trade_upsert_batch('[]') <> '{"results":[]}'::jsonb THEN
                RAISE EXCEPTION 'probe failed';
              END IF;
              r := public.sniper_trade_upsert_batch(jsonb_build_array(
                fixture_event('a'),fixture_event('a'),fixture_event('invalid') || '{"priceSol":"oops"}',
                fixture_event('b') || '{"mint":"bad"}',
                fixture_event('ignored') || '{"solAmount":null,"tokenAmount":null}',
                fixture_event('c'),fixture_event('d')))->'results';
              IF jsonb_array_length(r) <> 7 OR NOT ((r->1->>'duplicate')::boolean
                AND (r->2->>'error')::boolean AND (r->3->>'error')::boolean
                AND (r->4->>'ignored')::boolean) THEN
                RAISE EXCEPTION 'individual results failed: %', r;
              END IF;
              IF (SELECT array_agg(trade_count ORDER BY id) FROM paper_calls) <> ARRAY[1,2,3]::bigint[] THEN
                RAISE EXCEPTION 'Paper was not run once after each insert';
              END IF;
              IF (SELECT count(DISTINCT received_at) FROM sniper.token_trades) <> 3
                OR (SELECT count(DISTINCT evaluated_at) FROM paper_calls) <> 3 THEN
                RAISE EXCEPTION 'per-event timing failed';
              END IF;
              r := public.sniper_trade_upsert_batch(jsonb_build_array(
                fixture_event('a'),fixture_event('c'),fixture_event('d')))->'results';
              IF EXISTS (SELECT 1 FROM jsonb_array_elements(r) e WHERE e->>'duplicate' IS DISTINCT FROM 'true')
                THEN RAISE EXCEPTION 'replay not idempotent'; END IF;
              BEGIN
                PERFORM public.sniper_trade_upsert_batch(jsonb_build_array(
                  fixture_event('e'),fixture_event('explode'),fixture_event('f')));
                RAISE EXCEPTION 'expected rollback did not occur';
              EXCEPTION WHEN raise_exception THEN
                IF SQLERRM <> 'unexpected_paper_failure' THEN RAISE; END IF;
              END;
              IF (SELECT count(*) FROM sniper.token_trades) <> 3 OR (SELECT count(*) FROM paper_calls) <> 3 THEN
                RAISE EXCEPTION 'unexpected Paper error was not atomic';
              END IF;
              BEGIN
                PERFORM public.sniper_trade_upsert_batch(
                  (SELECT jsonb_agg(fixture_event(i::text)) FROM generate_series(1,17) i));
                RAISE EXCEPTION 'limit not enforced';
              EXCEPTION WHEN raise_exception THEN
                IF SQLERRM <> 'sniper_trade_batch_too_large' THEN RAISE; END IF;
              END;
              IF has_function_privilege('anon','public.sniper_trade_upsert_batch(jsonb)','EXECUTE')
                OR has_function_privilege('authenticated','public.sniper_trade_upsert_batch(jsonb)','EXECUTE')
                OR NOT has_function_privilege('service_role','public.sniper_trade_upsert_batch(jsonb)','EXECUTE') THEN
                RAISE EXCEPTION 'incorrect privileges';
              END IF;
            END $test$;
            SELECT 'BATCH_TEST_OK';
        """
        # Standalone -j accepts a semicolon followed by a blank line as a
        # statement delimiter, so PL/pgSQL body semicolons remain intact.
        commands = ";\n\n".join(
            "\n".join(line for line in stmt.splitlines() if line.strip())
            for stmt in pglast.split(sql)
        ) + ";\n\n"
        with tempfile.TemporaryDirectory() as data:
            subprocess.run([str(POSTGRES_BIN_PATH / "initdb"), "-D", data, "-A", "trust", "--no-locale"],
                           check=True, capture_output=True, text=True, timeout=60)
            result = subprocess.run([str(POSTGRES_BIN_PATH / "postgres"), "--single", "-j", "-D", data, "postgres"],
                                    input=commands, text=True, capture_output=True, timeout=60)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn("ERROR:", output, output)
            self.assertNotIn("FATAL:", output, output)
            self.assertIn('= "BATCH_TEST_OK"', output, output)
