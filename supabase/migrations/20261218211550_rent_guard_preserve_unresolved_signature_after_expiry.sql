-- Serialize only the approved wallet's order preparation with the one-time job.
CREATE OR REPLACE FUNCTION sniper.rent_reclaim_order_guard_20261218() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path='' AS $$
BEGIN
 IF EXISTS(SELECT 1 FROM sniper.rent_reclaim_batches_20261218 b WHERE b.telegram_id=NEW.telegram_id AND (b.status IN ('claimed','signed') OR (b.status='pending' AND b.expires_at>now()))) THEN
   PERFORM pg_catalog.pg_advisory_xact_lock(20261218,237);
   IF EXISTS(SELECT 1 FROM sniper.rent_reclaim_batches_20261218 b WHERE b.telegram_id=NEW.telegram_id AND b.status IN ('claimed','signed')
      AND b.items @> pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object('mint',NEW.mint))) THEN
     RAISE EXCEPTION 'rent_reclaim_in_progress_for_mint';
   END IF;
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sniper.rent_reclaim_order_guard_20261218() FROM PUBLIC,anon,authenticated;
