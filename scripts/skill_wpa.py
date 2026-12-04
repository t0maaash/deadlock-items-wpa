"""Vliv skillu hráče, který model WP nevidí (fáze 5).

Myšlenka: pokud předmět X kupují systematicky lepší hráči, než model čeká, vyjde jeho WPA nadsazené. Skill hráče
odhadneme z jeho OSTATNÍCH zápasů a odečteme ho:

  1. r_pm = průměr (won − pre_wp) přes nákupy hráče p v zápase m  ("o kolik hráč v zápase překonal model").
  2. τ² = kovariance r_pm dvou různých zápasů téhož hráče = rozptyl persistentního skillu, který model nevidí.
     θ_p,−m = shrunk průměr r_pm hráče z jeho ostatních zápasů (leave-one-match-out):
         θ_p,−m = (S_p − r_pm) / (N_p − 1 + k)
     (a) empirický Bayes k = σ²/τ² (θ = 0, pokud τ² ≤ 0); (b) citlivostní varianta s pevným k = 10.
     Hráč s jedním zápasem má θ = 0.
  3. Skill-adjusted WPA_i = mean(won − pre_wp − θ_p,−m) přes nákupy předmětu i.
  4. "Skill kupujících" předmětu i = mean(θ_p,−m) přes nákupy – jak moc lepší/horší hráči předmět kupují.

Leave-one-match-out zaručuje, že se do θ nepromítne výsledek zápasu, ve kterém se předmět kupuje. θ ale obsahuje
i efekt předmětů, které hráč kupuje v jiných zápasech (při ~20 nákupech na zápas je podíl jednoho předmětu malý).

    python scripts/skill_wpa.py

Výstupy: reports/skill_wpa_items.csv
"""
from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd


def main() -> None:
    con = duckdb.connect()
    con.execute("SET memory_limit='8GB'; SET temp_directory='data/duckdb_tmp'")
    # hrdina je v zápase unikátní -> (match_id, hero_id) identifikuje hráče
    con.execute("""
    CREATE TEMP TABLE pa AS SELECT DISTINCT match_id, hero_id, account_id FROM 'data/states/purchase/*.parquet'
    """)
    con.execute("""
    CREATE TEMP TABLE pm AS
    SELECT p.match_id, p.hero_id, a.account_id, avg(p.won - p.pre_wp) r, count(*) c
    FROM 'data/purchase_wp/*.parquet' p JOIN pa a USING (match_id, hero_id)
    GROUP BY ALL
    """)
    # Persistentní skill mimo model: kovariance reziduí dvou RŮZNÝCH zápasů téhož hráče
    #   τ² = Σ_p (S_p² − Σ_m r_pm²) / Σ_p N_p (N_p − 1) − r̄²
    sw2, tau2 = con.execute("""
    WITH t AS (SELECT account_id, sum(r) s, sum(r * r) s2, count(*) n FROM pm GROUP BY 1)
    SELECT (SELECT var_samp(r) FROM pm),
           sum(s * s - s2) / sum(n * (n - 1)) - pow((SELECT avg(r) FROM pm), 2) FROM t
    """).fetchall()[0]
    print(f"rozptyl reziduí zápasu σ = {np.sqrt(sw2) * 100:.1f} pb; kovariance dvou zápasů téhož hráče "
          f"τ² = {tau2 * 1e4:+.2f} pb²  (τ = {np.sign(tau2) * np.sqrt(abs(tau2)) * 100:+.2f} pb)")
    print("  podle počtu zápasů hráče:")
    print(con.sql("""
    WITH t AS (SELECT account_id, sum(r) s, sum(r * r) s2, count(*) n FROM pm GROUP BY 1)
    SELECT CASE WHEN n < 5 THEN '2-4' WHEN n < 10 THEN '5-9' ELSE '10+' END skupina, count(*) hracu,
           round((sum(s * s - s2) / sum(n * (n - 1))) * 1e4, 2) kovariance_pb2
    FROM t WHERE n > 1 GROUP BY 1 ORDER BY 1
    """))
    # Varianty θ: (a) empirický Bayes k = σ²/τ² (θ = 0, pokud τ² ≤ 0), (b) citlivostní – pevné k = 10
    variants = {"eb": (sw2 / tau2) if tau2 > 0 else None, "k10": 10.0}
    for tag, k in variants.items():
        expr = "0.0" if k is None else f"(t.s - pm.r) / (t.n - 1 + {k})"
        con.execute(f"""
        CREATE OR REPLACE TEMP TABLE th_{tag} AS
        WITH t AS (SELECT account_id, sum(r) s, count(*) n FROM pm GROUP BY 1)
        SELECT pm.match_id, pm.hero_id, {expr} AS theta, t.n FROM pm JOIN t USING (account_id)
        """)
        print(f"varianta {tag}: k = {k}")
    print("Předpovídá skill z ostatních zápasů (k = 10) reziduum v tomto zápase? Decily θ (pb):")
    print(con.sql("""
    SELECT dec, round(avg(theta) * 100, 2) theta_pb, round(avg(r) * 100, 2) r_pb, count(*) n FROM (
      SELECT th.theta, pm.r, ntile(10) OVER (ORDER BY th.theta) dec FROM th_k10 th JOIN pm USING (match_id, hero_id)
      WHERE th.n > 1) GROUP BY 1 ORDER BY 1
    """))
    con.execute("""
    CREATE TEMP TABLE th AS SELECT e.match_id, e.hero_id, e.theta theta_eb, k.theta theta_k10
    FROM th_eb e JOIN th_k10 k USING (match_id, hero_id)
    """)

    res = con.sql("""
    WITH r AS (
      SELECT p.tier, p.name, p.match_id, sum(p.won - p.pre_wp) rs, sum(p.won - p.pre_wp - th.theta_eb) ra,
             sum(p.won - p.pre_wp - th.theta_k10) rk, sum(th.theta_k10) st, count(*) c
      FROM 'data/purchase_wp/*.parquet' p JOIN th USING (match_id, hero_id) GROUP BY ALL
    )
    SELECT tier, name, sum(c) buys, sum(rs) / sum(c) * 100 wpa, sum(ra) / sum(c) * 100 wpa_skill_adj,
           sum(rk) / sum(c) * 100 wpa_skill_k10,
           sqrt(sum(ra * ra)) / sum(c) * 100 se, sum(st) / sum(c) * 100 buyer_skill
    FROM r GROUP BY ALL ORDER BY tier, wpa_skill_adj DESC
    """).df()
    res["wpa_low"] = res["wpa_skill_adj"] - 1.96 * res["se"]
    res["wpa_high"] = res["wpa_skill_adj"] + 1.96 * res["se"]
    res["significant"] = (res["wpa_low"] > 0) | (res["wpa_high"] < 0)
    res = res.round(3)
    res.to_csv("reports/skill_wpa_items.csv", index=False)

    b = res[res["buys"] >= 1000]
    print(f"\n{len(b)} předmětů s ≥ 1 000 nákupy")
    print(f"sm. odch. WPA {b['wpa'].std():.3f} pb, skill kupujících (k=10) {b['buyer_skill'].std():.3f} pb, "
          f"max |skill kupujících| {b['buyer_skill'].abs().max():.3f} pb")
    for c in ("wpa_skill_adj", "wpa_skill_k10"):
        print(f"{c}: Spearman s WPA {b['wpa'].corr(b[c], method='spearman'):.3f}, "
              f"max |rozdíl| {(b[c] - b['wpa']).abs().max():.3f} pb")
    print(f"korelace WPA a skillu kupujících: {b['wpa'].corr(b['buyer_skill']):.3f}")
    print(f"významných po odečtení skillu: {int(b['significant'].sum())} z {len(b)}")
    pd.set_option("display.width", 200)
    cols = ["tier", "name", "buys", "wpa", "buyer_skill", "wpa_skill_k10", "se"]
    print("\nNejvyšší průměrné θ kupujících (k = 10):")
    print(b.sort_values("buyer_skill", ascending=False)[cols].head(10).to_string(index=False))
    print("\nNejnižší průměrné θ kupujících (k = 10):")
    print(b.sort_values("buyer_skill")[cols].head(10).to_string(index=False))
    for t, d in b.groupby("tier"):
        d = d.sort_values("wpa_skill_adj", ascending=False)
        print(f"T{t} TOP:", ", ".join(f"{r['name']} {r.wpa_skill_adj:+.2f}" for _, r in d.head(4).iterrows()),
              "| BOTTOM:", ", ".join(f"{r['name']} {r.wpa_skill_adj:+.2f}" for _, r in d.tail(4).iloc[::-1].iterrows()))


if __name__ == "__main__":
    main()
