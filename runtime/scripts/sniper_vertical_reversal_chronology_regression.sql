-- Read-only synthetic tape regression. No writes and no real trades are replayed.
WITH fixtures(scenario, prices, stale, expected_reversal) AS (
 VALUES ('continuous_rise', ARRAY[1,2,3,4,5,6,7]::numeric[],false,false),
        ('spike_then_fall', ARRAY[1,4,3.9,3.8,3.7,3.6,3.5]::numeric[],false,true),
        ('interleaved_small_buys',ARRAY[1,4,3.9,3.95,3.8,3.85,3.7]::numeric[],false,true),
        ('recover_to_new_high',ARRAY[1,4,3.8,3.6,3.5,4.2,4.5]::numeric[],false,false),
        ('stale_tape_late_receipt',ARRAY[1,4,3.9,3.8,3.7,3.6,3.5]::numeric[],true,false)
), ticks AS (
 SELECT scenario, expected_reversal, price, seq,
        now()-(cardinality(prices)-seq)*interval '1 sec'
             -CASE WHEN stale THEN interval '40 seconds' ELSE interval '0' END AS event_at,
        now() AS received_at
 FROM fixtures CROSS JOIN LATERAL unnest(prices) WITH ORDINALITY AS x(price,seq)
), tape AS (
 SELECT *, row_number() OVER(PARTITION BY scenario ORDER BY event_at DESC,seq DESC) rn,
        lag(price) OVER(PARTITION BY scenario ORDER BY event_at DESC,seq DESC) newer,
        lead(price) OVER(PARTITION BY scenario ORDER BY event_at DESC,seq DESC) older,
        lead(event_at) OVER(PARTITION BY scenario ORDER BY event_at DESC,seq DESC) older_at
 FROM ticks
), stats AS (
 SELECT scenario,expected_reversal,
        count(*) FILTER(WHERE rn<=6 AND price<newer) AS inverted_down,
        count(*) FILTER(WHERE rn<=6 AND price<older) AS corrected_down,
        max(price) peak,(array_agg(price ORDER BY rn DESC))[1] first_price,
        (array_agg(price ORDER BY rn))[1] last_price,max(event_at) latest,
        bool_and(event_at>older_at) FILTER(WHERE older_at IS NOT NULL) AS positive_intervals
 FROM tape GROUP BY scenario,expected_reversal
), decision AS (
 SELECT *, corrected_down>=3 AND peak>=2*first_price AND last_price<peak
           AND latest>=now()-interval '10 seconds' AS actual_reversal FROM stats
)
SELECT scenario,inverted_down,corrected_down,positive_intervals,expected_reversal,actual_reversal,
       actual_reversal=expected_reversal AND positive_intervals AS passed
FROM decision ORDER BY scenario;
