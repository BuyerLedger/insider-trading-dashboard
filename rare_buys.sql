-- Used by rare_buys.py. Same scoring as surprise_scan_5, limited to the last 10 days.
WITH lines AS (
  SELECT v.id, v.transaction_date::date AS d, v.ticker, v.insider_name, v.insider_title,
         NULLIF(v.shares_bought::float8, 'NaN'::float8) AS shares_bought, NULLIF(v.shares_owned_following::float8, 'NaN'::float8) AS shares_owned_following,
         NULLIF(v.est_value::float8, 'NaN'::float8) AS est_value, NULLIF(v.market_cap::float8, 'NaN'::float8) AS market_cap,
         NULLIF(t.mom_90d_pct::float8, 'NaN'::float8) AS mom_90d_pct, NULLIF(t.mom_365d_pct::float8, 'NaN'::float8) AS mom_365d_pct,
         NULLIF(t.pct_from_52w_high::float8, 'NaN'::float8) AS pct_from_52w_high, NULLIF(t.pct_from_52w_low::float8, 'NaN'::float8) AS pct_from_52w_low,
         COALESCE('b' || t.buyer_id::text, 'n' || v.insider_name) AS bkey,
         COALESCE(bu.buyer_type, 'person') AS btype
  FROM insider_trades_open_market v
  JOIN insider_trades t ON t.id = v.id
  LEFT JOIN buyers bu ON bu.buyer_id = t.buyer_id
  WHERE v.transaction_date::date >= DATE '2024-01-01'
),
ev AS (   -- one row per buyer + stock + day
  SELECT bkey, ticker, d,
         MAX(insider_name) AS insider_name, MAX(insider_title) AS insider_title, MAX(btype) AS btype,
         SUM(shares_bought) AS sh, SUM(est_value) AS val, MAX(market_cap) AS mc,
         MAX(shares_owned_following) AS owned_after,
         MAX(mom_365d_pct) AS m365, MAX(pct_from_52w_high) AS p_hi, MAX(pct_from_52w_low) AS p_lo
  FROM lines
  GROUP BY bkey, ticker, d
),
f AS (
  SELECT e.*,
    CASE WHEN e.mc > 0 THEN e.val / e.mc * 100 END AS pct_co,
    CASE WHEN e.owned_after - e.sh > 0 THEN e.sh / (e.owned_after - e.sh) * 100 END AS stake_up_pct,
    (e.owned_after IS NOT NULL AND e.owned_after <= e.sh * 1.01) AS new_position,
    e.val / NULLIF(MAX(e.val) OVER (PARTITION BY e.bkey ORDER BY e.d
                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS x_prior_max,
    e.d - LAG(e.d) OVER (PARTITION BY e.bkey ORDER BY e.d) AS gap_days,
    COUNT(*) OVER (PARTITION BY e.bkey, e.ticker ORDER BY e.d
                   RANGE BETWEEN INTERVAL '365 days' PRECEDING AND CURRENT ROW) AS buys_365,
    (e.val / NULLIF(e.sh, 0)) / NULLIF(LAG(e.val / NULLIF(e.sh, 0))
        OVER (PARTITION BY e.bkey, e.ticker ORDER BY e.d), 0) AS px_vs_last,
    (SELECT COUNT(DISTINCT e2.bkey) FROM ev e2
      WHERE e2.ticker = e.ticker AND e2.d BETWEEN e.d - 13 AND e.d
        AND (e2.insider_title ILIKE '%chief%' OR e2.insider_title ILIKE '%CEO%'
             OR e2.insider_title ILIKE '%CFO%' OR e2.insider_title ILIKE '%president%')) AS officers_14d
  FROM ev e
),
h AS (
  SELECT g.*,
    COALESCE(g.pct_co >= 5, false)                                  AS fa,
    COALESCE(g.x_prior_max >= 10, false)                            AS fb,
    COALESCE(g.stake_up_pct >= 100 AND NOT g.new_position, false)   AS fc,
    COALESCE(g.new_position AND g.val >= 250000, false)             AS fd,
    COALESCE(g.gap_days >= 365, false)                              AS fe,
    COALESCE(g.buys_365 >= 8, false)                                AS ff,
    COALESCE(g.px_vs_last <= 0.7, false)                            AS fg,
    COALESCE(g.p_lo <= 3, false)                                    AS fh,
    COALESCE(g.p_hi >= -2, false)                                   AS fi,
    COALESCE(g.m365 >= 100, false)                                  AS fj,
    COALESCE(g.officers_14d >= 3, false)                            AS fk,
    COALESCE(g.val >= 5000000, false)                               AS fl
  FROM f g
  WHERE g.btype NOT IN ('institution', 'market_maker')
    AND g.insider_name !~* '(capital|advisors|partners|fund|holding|management|llc|l\.p\.|\ylp\y|trust|asset|investment|ventures|bros|s\.a\.|\yse\y|\ycorp|\yinc\y|\yltd)'
),
h2 AS (
  SELECT h.*,
         (h.fa::int * 3 + h.fb::int * 4 + h.fk::int * 2 + h.fi::int * 2 + h.fj::int * 2 + h.fd::int * 1) AS score
  FROM h
)
SELECT d, ticker, insider_name, insider_title,
       ROUND(val::numeric) AS value_usd,
       ROUND(pct_co::numeric, 1) AS pct_of_company,
       score,
       concat_ws(', ',
         CASE WHEN fa THEN '5%+ of company' END,
         CASE WHEN fb THEN '10x biggest earlier buy' END,
         CASE WHEN fk THEN '3+ officers buying' END,
         CASE WHEN fi THEN 'near 52w high' END,
         CASE WHEN fj THEN 'after stock doubled' END,
         CASE WHEN fd THEN 'new position' END) AS why,
       concat_ws(', ',
         CASE WHEN fc THEN 'doubled holding' END,
         CASE WHEN fe THEN 'back after 12+ months' END,
         CASE WHEN fg THEN '30%+ below own last price' END,
         CASE WHEN ff THEN 'serial buyer' END,
         CASE WHEN fl THEN '$5M+' END) AS also,
       bkey
FROM h2
WHERE d >= CURRENT_DATE - 10 AND score >= __MIN_SCORE__
ORDER BY score DESC, val DESC;
