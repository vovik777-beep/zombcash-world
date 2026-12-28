-- Read-only, bounded 7-day outcome review. Run manually, NEVER in candidate hot path.
-- Exact source combinations avoid assigning the same trade's profit to every tag.
-- 48h recent slice is held out from the earlier 5-day slice. This compares only
-- executed positions, not missed markets or counterfactual fills.
WITH base AS MATERIALIZED (
    SELECT p.opened_at, p.closed_at, p.initial_invested_sol AS cost,
           p.net_pnl_sol AS pnl, p.net_pnl_pct AS pnl_pct,
           p.peak_net_pnl_pct AS peak_pct, p.close_reason,
           COALESCE(p.source_attribution->>'candidate_feed','unknown') AS feed,
           COALESCE(p.source_attribution->>'execution_route','unknown') AS route,
           COALESCE(keys.families, ARRAY[]::text[]) AS families,
           p.opened_at >= now() - interval '48 hours' AS recent
    FROM sniper.positions p
    LEFT JOIN LATERAL (
        SELECT ARRAY_AGG(DISTINCT family ORDER BY family) AS families
        FROM (
            SELECT CASE k
                     WHEN 'gmgn_signal' THEN 'gmgn_featured_signal'
                     WHEN 'gmgn_dev_burn' THEN 'gmgn_featured_signal'
                     WHEN 'gmgn_volume_burst' THEN 'gmgn_featured_signal'
                     WHEN 'telegram:gmgn' THEN 'gmgn_featured_signal'
                     WHEN 'dex_latest_boost' THEN 'dex_boost'
                     WHEN 'dex_top_boost' THEN 'dex_boost'
                     ELSE k
                   END AS family
            FROM jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(p.source_attribution->'source_keys')='array'
                     THEN p.source_attribution->'source_keys'
                     ELSE '[]'::jsonb END
            ) AS x(k)
        ) normalized
    ) keys ON true
    WHERE p.status='closed'
      AND p.opened_at >= now() - interval '7 days'
      AND p.closed_at IS NOT NULL
      AND p.net_pnl_sol IS NOT NULL
      AND p.initial_invested_sol > 0
      AND NOT COALESCE(p.quote_valuation_pending,false)
)
SELECT feed, route, families,
       COUNT(*) AS trades,
       COUNT(*) FILTER (WHERE NOT recent) AS earlier_trades,
       COUNT(*) FILTER (WHERE recent) AS recent_trades,
       ROUND(100 * SUM(pnl) FILTER (WHERE NOT recent)
             / NULLIF(SUM(cost) FILTER (WHERE NOT recent),0), 2) AS earlier_roi_pct,
       ROUND(100 * SUM(pnl) FILTER (WHERE recent)
             / NULLIF(SUM(cost) FILTER (WHERE recent),0), 2) AS recent_roi_pct,
       ROUND(SUM(pnl),6) AS trading_pnl_sol,
       ROUND(SUM(pnl) FILTER (WHERE pnl>0)
             / NULLIF(-SUM(pnl) FILTER (WHERE pnl<0),0),3) AS profit_factor,
       COUNT(*) FILTER (WHERE pnl_pct>=100) AS winners_100pct,
       ROUND(SUM(pnl) FILTER (WHERE pnl_pct>=100),6) AS winners_100pct_pnl_sol,
       COUNT(*) FILTER (WHERE peak_pct>=12 AND pnl<=0) AS peak12_then_nonpositive,
       COUNT(*) FILTER (WHERE close_reason='stagnant') AS stagnant_exits,
       CASE
          WHEN feed='unknown' OR cardinality(families)=0 THEN 'unattributed'
          WHEN COUNT(*) FILTER (WHERE NOT recent)<50 OR COUNT(*) FILTER (WHERE recent)<30
            THEN 'insufficient_sample'
          WHEN SUM(pnl) FILTER (WHERE NOT recent)>0 AND SUM(pnl) FILTER (WHERE recent)>0
            THEN 'prospective_review_only'
          ELSE 'not_validated'
       END AS review_status
FROM base
GROUP BY feed, route, families
HAVING COUNT(*) >= 10
ORDER BY trades DESC, feed, route, families;
