"""Kontroly rekonstruovaného stavu (data/work.duckdb z build_states.py).

    python scripts/validate_states.py
"""
from __future__ import annotations

import duckdb

con = duckdb.connect("data/work.duckdb", read_only=True)
q = lambda s: print(con.sql(s))  # noqa: E731

print("1) Konec zápasu: kills z death_details vs. finální kills hráčů (součet za tým)")
q("""
WITH fin AS (
  SELECT match_id, sum(CASE WHEN team='Team0' THEN kills END) k0, sum(CASE WHEN team='Team1' THEN kills END) k1
  FROM raw SEMI JOIN matches USING (match_id) GROUP BY 1
), ev AS (
  SELECT e.match_id, e.kills0, e.kills1 FROM events e
  JOIN (SELECT match_id, max(t) t FROM events GROUP BY 1) l USING (match_id, t)
)
SELECT count(*) zapasy,
       round(avg((fin.k0 = ev.kills0 AND fin.k1 = ev.kills1)::INT)*100, 1) AS presna_shoda_pct,
       round(avg(abs(fin.k0 - ev.kills0) + abs(fin.k1 - ev.kills1)), 2) AS prum_abs_rozdil,
       round(avg(fin.k0 + fin.k1), 1) AS prum_kills_celkem
FROM fin JOIN ev USING (match_id)
""")

print("2) Počet mrtvých nikdy < 0 ani > 6; hodnota předmětů nikdy < 0")
q("""
SELECT min(least(dead0, dead1)) min_dead, max(greatest(dead0, dead1)) max_dead,
       min(least(items0, items1)) min_items FROM events
""")

print("3) Interpolace net worth: odhad leadu ve snímku k z k−1 a k+1 (leave-one-out)")
q("""
WITH s AS (
  SELECT match_id, ts, nw0 - nw1 lead,
         lag(ts) OVER w pts, lag(nw0 - nw1) OVER w plead,
         lead(ts) OVER w nts, lead(nw0 - nw1) OVER w nlead
  FROM snaps WINDOW w AS (PARTITION BY match_id ORDER BY ts)
), e AS (
  SELECT ts, lead, plead + (nlead - plead) * (ts - pts)::DOUBLE / (nts - pts) AS est
  FROM s WHERE pts IS NOT NULL AND nts IS NOT NULL AND ts IN (360, 540, 720, 900, 1200, 1500, 1800, 2100, 2400)
)
SELECT ts/60 minuta, count(*) n, round(avg(abs(lead - est))) mae_souls, round(median(abs(lead))) median_abs_lead,
       round(avg((sign(lead) = sign(est))::INT)*100, 1) shoda_znamenka_pct
FROM e GROUP BY 1 ORDER BY 1
""")
print("   (pozn.: leave-one-out má dvojnásobnou mezeru než skutečná interpolace -> horní odhad chyby)")

print("4) Ukázka stavu jednoho nákupu tier 4")
q("""
SELECT name, t, nw_own, nw_enemy, items_own, items_enemy, kills_own, kills_enemy, dead_own, dead_enemy,
       obj_t1_own, obj_t2_own, mid_own, won
FROM 'data/states/purchase/*.parquet' WHERE tier = 4 LIMIT 3
""")

print("5) Hodnota předmětů v ruce vs. interpolovaný net worth (podíl utracených soulů)")
q("""
SELECT (t//300)*5 AS minuta, count(*) n,
       round(median(items_own / nullif(nw_own, 0)), 3) median_podil,
       round(avg((items_own > nw_own * 1.05)::INT)*100, 1) AS items_gt_nw_pct
FROM 'data/states/train/*.parquet' WHERE t >= 180 GROUP BY 1 ORDER BY 1 LIMIT 10
""")
