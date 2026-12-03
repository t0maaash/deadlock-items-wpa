"""Hrubý náhled: jak moc net-worth lead předpovídá výhru a jak vypadá WR vs. "pre-buy WP".

Pozor – tohle NENÍ finální model. Pre-buy WP je zde jen empirický winrate v koši
(čas posledního snímku × net-worth lead týmu), bez objektivů, smrtí a ranku.
Slouží k ověření, že selection bias v datech je a že stav hry nese signál.

    python scripts/eda_quick_wpa.py data/sample.parquet data/purchases_raw.parquet
"""
from __future__ import annotations

import sys

import duckdb

sample, purchases = sys.argv[1], sys.argv[2]
con = duckdb.connect()

# Net worth týmu v každém snímku (časy snímků jsou v zápase pro všechny hráče stejné).
con.execute(f"""
CREATE TABLE snap AS
WITH x AS (
  SELECT match_id, team, won,
         unnest("stats.time_stamp_s")::INT ts, unnest("stats.net_worth")::BIGINT nw
  FROM '{sample}'
)
SELECT match_id, ts,
       sum(CASE WHEN team='Team0' THEN nw ELSE -nw END) lead0,
       any_value(CASE WHEN team='Team0' THEN won::INT END) won0
FROM x GROUP BY ALL
""")

# Koše: čas snímku × lead po 2000 soulů (oříznuto na ±30k).
con.execute("""
CREATE TABLE wp_bins AS
WITH s AS (
  SELECT ts, greatest(-15, least(15, round(lead0/2000)))::INT b, won0 FROM snap
  UNION ALL
  SELECT ts, greatest(-15, least(15, round(-lead0/2000)))::INT b, 1-won0 FROM snap   -- zrcadlo z pohledu Team1
)
SELECT ts, b, count(*) n, avg(won0) wp FROM s GROUP BY ALL
""")

print("Přesnost 'vede v net worth => vyhraje' podle času snímku:")
print(con.sql("""
SELECT ts/60 AS minuta, count(*) zapasy,
       round(avg(((lead0>0)::INT = won0)::INT)*100,1) AS presnost_pct
FROM snap WHERE lead0<>0 AND ts IN (180,360,540,720,900,1200,1500,1800,2100,2400)
GROUP BY 1 ORDER BY 1
"""))

# Pro každý nákup: poslední snímek před nákupem a jeho lead z pohledu kupujícího.
con.execute(f"""
CREATE TABLE pb AS
SELECT p.*, s.ts snap_ts,
       greatest(-15, least(15, round((CASE WHEN p.team='Team0' THEN s.lead0 ELSE -s.lead0 END)/2000)))::INT b
FROM '{purchases}' p
ASOF JOIN snap s ON p.match_id = s.match_id AND p.t >= s.ts
""")
con.execute("CREATE TABLE pw AS SELECT pb.*, w.wp FROM pb JOIN wp_bins w ON w.ts = pb.snap_ts AND w.b = pb.b")

print("\nTier 4, >=3000 nákupů, seřazeno podle hrubého WPA (WR − pre-buy WP):")
print(con.sql("""
SELECT name, count(*) n, round(avg(won::INT)*100,1) wr, round(avg(wp)*100,1) pre_buy_wp,
       round((avg(won::INT)-avg(wp))*100,2) wpa_hruby, round(median(t)/60,1) med_min
FROM pw WHERE tier=4 GROUP BY name HAVING n>=3000 ORDER BY wpa_hruby DESC
"""))
print("\nKorelace mezi WR a pre-buy WP přes předměty (tier 3+4):")
print(con.sql("""
SELECT tier, round(corr(wr, wp),3) corr_wr_prebuy, count(*) predmetu FROM (
  SELECT tier, name, avg(won::INT) wr, avg(wp) wp, count(*) n FROM pw WHERE tier>=3 GROUP BY ALL HAVING n>=1000
) GROUP BY tier ORDER BY tier
"""))
