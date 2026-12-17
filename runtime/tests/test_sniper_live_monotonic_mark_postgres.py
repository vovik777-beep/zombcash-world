"""Regression for out-of-order and duplicate Live price observations."""
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import pglast
    from pgserver._commands import POSTGRES_BIN_PATH
except ImportError:
    POSTGRES_BIN_PATH = None

MIGRATION = Path(__file__).resolve().parents[1] / "supabase/migrations/20261217182530_sniper_live_monotonic_price_marks.sql"


@unittest.skipIf(POSTGRES_BIN_PATH is None, "optional PostgreSQL integration")
class LiveMonotonicMarkTests(unittest.TestCase):
    def test_late_duplicate_future_and_parked_marks(self):
        sql = """
          CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE service_role;
          CREATE SCHEMA sniper;
          CREATE TABLE sniper.user_settings(telegram_id bigint,min_price_move_pct numeric);
          CREATE TABLE sniper.positions(telegram_id bigint,mint text,status text,quantity numeric,
            last_mark_price numeric,last_mark_at timestamptz,last_movement_at timestamptz,last_price_sol numeric,
            expected_exit_sol numeric,gross_pnl_sol numeric,net_pnl_sol numeric,net_pnl_pct numeric,
            peak_net_pnl_pct numeric,realized_proceeds_sol numeric,initial_invested_sol numeric,
            invested_sol numeric,total_fees_sol numeric,updated_at timestamptz);
          INSERT INTO sniper.user_settings VALUES (1,0.2);
          INSERT INTO sniper.positions(telegram_id,mint,status,quantity,initial_invested_sol,total_fees_sol)
            VALUES (1,'fixture','open',100,1,0.01),(1,'fixture','parked',100,1,0.01);
        """ + MIGRATION.read_text() + """
          DO $t$
          DECLARE t timestamptz := now()-interval '10 seconds';
          BEGIN
            IF public.sniper_live_position_mark('fixture',0.02,t)<>1 THEN
              RAISE EXCEPTION 'new observation did not update exactly one position';
            END IF;
            IF public.sniper_live_position_mark('fixture',0.001,t-interval '1 second')<>0
              OR public.sniper_live_position_mark('fixture',0.02,t)<>0
              OR public.sniper_live_position_mark('fixture',0.09,now()+interval '1 hour')<>0 THEN
              RAISE EXCEPTION 'old, duplicate, or invalid future observation was accepted';
            END IF;
            IF NOT EXISTS(SELECT FROM sniper.positions WHERE status='open' AND last_mark_at=t
              AND last_mark_price=0.02 AND net_pnl_sol=0.99 AND peak_net_pnl_pct=99) THEN
              RAISE EXCEPTION 'fresh mark or profit accounting lost';
            END IF;
            IF public.sniper_live_position_mark('fixture',0.015,t+interval '1 second')<>1 THEN
              RAISE EXCEPTION 'newer price did not update';
            END IF;
            IF NOT EXISTS(SELECT FROM sniper.positions WHERE status='open'
                AND last_mark_price=0.015 AND net_pnl_sol=0.49 AND peak_net_pnl_pct=99
                AND last_movement_at=t+interval '1 second') THEN
              RAISE EXCEPTION 'newer price did not preserve peak or update movement';
            END IF;
            IF EXISTS(SELECT FROM sniper.positions WHERE status='parked' AND last_mark_at IS NOT NULL)
              OR has_function_privilege('anon','public.sniper_live_position_mark(text,numeric,timestamptz)','EXECUTE')
              OR NOT has_function_privilege('service_role','public.sniper_live_position_mark(text,numeric,timestamptz)','EXECUTE') THEN
              RAISE EXCEPTION 'parked position or privileges modified incorrectly';
            END IF;
          END $t$;
          SELECT 'MONOTONIC_MARK_OK';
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
            self.assertIn('= "MONOTONIC_MARK_OK"',output,output)
