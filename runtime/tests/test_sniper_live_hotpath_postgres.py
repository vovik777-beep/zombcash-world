"""Optional integration test for Live event ingestion and snapshot privileges."""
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
MIGRATION = MIGRATIONS / "20261217181751_sniper_live_hotpath_skip_inactive_paper_and_restrict_snapshot.sql"


@unittest.skipIf(POSTGRES_BIN_PATH is None, "optional PostgreSQL integration")
class LiveHotPathPostgresTests(unittest.TestCase):
    def test_preserve_events_and_paper_state_and_restrict_snapshot(self):
        setup = """
          CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role;
          CREATE SCHEMA sniper;
          CREATE TABLE sniper.user_settings(telegram_id bigint,mode text,enabled bool);
          CREATE TABLE sniper.paper_positions(telegram_id bigint,mint text,status text);
          CREATE TABLE sniper.token_trades(
            id bigint generated always as identity primary key,
            mint text,signature text unique,trader text,side text,sol_amount numeric,
            token_amount numeric,price_sol numeric,market_cap_sol numeric,
            v_sol_in_bonding_curve numeric,v_tokens_in_bonding_curve numeric,
            event_at timestamptz,received_at timestamptz,source text
          );
          CREATE TABLE sniper.paper_calls(mint text);
          CREATE FUNCTION public.sniper_paper_engine_process(p_mint text)
          RETURNS jsonb LANGUAGE sql AS $f$
          INSERT INTO sniper.paper_calls VALUES(p_mint) RETURNING '{}'::
          jsonb $f$;
          CREATE FUNCTION public.sniper_live_open_positions_v2() RETURNS jsonb
          LANGUAGE sql SECURITY DEFINER AS $f$ SELECT '[]'::jsonb $f$;
          CREATE FUNCTION public.fixture_event(sig text,m text)
          RETURNS jsonb LANGUAGE sql AS $f$
          SELECT jsonb_build_object('mint',m,'signature',sig,'side','buy',
            'solAmount','0.002','tokenAmount','20','eventAt',1700000000000,'source','pumpdev')
          $f$;
        """
        checks = """
          INSERT INTO sniper.user_settings VALUES (1,'live',true),(2,'paper',false);
          DO $t$ DECLARE m text:=repeat('A',32); other text:=repeat('B',32); r jsonb;
          BEGIN
            r:=public.sniper_trade_upsert(public.fixture_event('s1',m));
            IF r->>'signature'<>'s1' OR (r->>'priceSol')::numeric<>0.0001
              OR (r->>'eventAt')::bigint<>1700000000000 THEN
              RAISE EXCEPTION 'Live insert output or timestamp changed';
            END IF;
            IF EXISTS (SELECT FROM sniper.paper_calls) THEN
              RAISE EXCEPTION 'disabled paper account was processed';
            END IF;
            r:=public.sniper_trade_upsert(public.fixture_event('s1',m));
            IF r->>'duplicate'<>'true' OR (SELECT count(*) FROM sniper.token_trades)<>1 THEN
              RAISE EXCEPTION 'signature dedupe changed';
            END IF;
            INSERT INTO sniper.paper_positions VALUES (2,other,'open');
            PERFORM public.sniper_trade_upsert(public.fixture_event('s2',m));
            IF EXISTS(SELECT FROM sniper.paper_calls) THEN
              RAISE EXCEPTION 'unrelated disabled paper position caused work';
            END IF;
            PERFORM public.sniper_trade_upsert(public.fixture_event('s3',other));
            IF (SELECT count(*) FROM sniper.paper_calls WHERE mint=other)<>1 THEN
              RAISE EXCEPTION 'disabled paper account open position lost processing';
            END IF;
            UPDATE sniper.user_settings SET enabled=true WHERE telegram_id=2;
            PERFORM public.sniper_trade_upsert(public.fixture_event('s4',m));
            PERFORM public.sniper_trade_upsert(public.fixture_event('s4',m));
            IF (SELECT count(*) FROM sniper.paper_calls WHERE mint=m)<>1 THEN
              RAISE EXCEPTION 'enabled paper handling or dedupe changed';
            END IF;
            IF (SELECT count(*) FROM sniper.token_trades)<>4 THEN
              RAISE EXCEPTION 'event writes missing';
            END IF;
            IF has_function_privilege('anon','public.sniper_live_open_positions_v2()','execute')
               OR has_function_privilege('authenticated','public.sniper_live_open_positions_v2()','execute')
               OR NOT has_function_privilege('service_role','public.sniper_live_open_positions_v2()','execute') THEN
              RAISE EXCEPTION 'invalid snapshot privileges';
            END IF;
          END $t$;
          SELECT 'HOTPATH_OK';
        """
        sql = setup + "BEGIN;\n" + MIGRATION.read_text() + "\nCOMMIT;\n" + checks
        commands = ";\n\n".join("\n".join(line for line in stmt.splitlines() if line.strip()) for stmt in pglast.split(sql))+";\n\n"
        with tempfile.TemporaryDirectory() as data:
            subprocess.run([str(POSTGRES_BIN_PATH/"initdb"),"-D",data,"-A","trust","--no-locale"],
                           check=True,capture_output=True,text=True,timeout=60)
            result=subprocess.run([str(POSTGRES_BIN_PATH/"postgres"),"--single","-j","-D",data,"postgres"],
                                  input=commands,capture_output=True,text=True,timeout=60)
            output=result.stdout+result.stderr
            self.assertEqual(result.returncode,0,output)
            self.assertNotIn("ERROR:",output,output)
            self.assertNotIn("FATAL:",output,output)
            self.assertIn('= "HOTPATH_OK"',output,output)
