"""Fáze 3: matice protipředmětů (PLAN_LIVE.md, oddíl 2, bod 5).

Pro dvojici (předmět, nepřátelský hrdina H):
    Δ = [r(předmět | H u nepřátel) − r(předmět)] − [r(ostatní předměty tieru | H) − r(ostatní předměty tieru)]
Druhá závorka odečítá obecný vliv H na rezidua (WP model zná složení jen přibližně).
SE je clusterovaná po zápasech, odhad se smršťuje k nule (empirický Bayes, rozptyl skutečných efektů z
dat). Kontrola šumu: podíl |z| > 1,96 proti 5 % a počet objevů po Benjamini–Hochbergovi (FDR 10 %).

    python scripts/counter_matrix.py

Výstupy: reports/counter_matrix.csv (všechny dvojice), reports/counter_top.csv (5 nejlepších předmětů
proti každému hrdinovi, jen průkazné po FDR)
"""
from __future__ import annotations

import pathlib

import duckdb
import numpy as np
import pandas as pd
import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIN_N = 2000


def main() -> None:
    con = duckdb.connect()
    con.execute("SET threads=8; SET memory_limit='8GB'; SET temp_directory='data/duckdb_tmp'; "
                "SET preserve_insertion_order=false")
    # per zápas × předmět × nepřátelský hrdina: součty r (pro clusterovanou SE)
    con.execute("""
    CREATE TABLE g AS
    WITH b AS (
      SELECT x.match_id, x.item_id, w.tier, w.won - w.pre_wp r, x.enemy_heroes
      FROM 'data/context/*.parquet' x JOIN 'data/purchase_wp/*.parquet' w USING (match_id, hero_id, item_id, t)
      WHERE x.t >= 300
    )
    SELECT match_id, item_id, tier, h, sum(r) s, count(*) n
    FROM (SELECT match_id, item_id, tier, r, unnest(enemy_heroes) h FROM b) GROUP BY ALL
    """)
    # celkové průměry: předmět, tier; předmět × H, tier × H
    con.execute("""
    CREATE TABLE ih AS
    SELECT item_id, tier, h, sum(s) s, sum(n) n, count(*) m FROM g GROUP BY ALL
    """)
    ih = con.execute("SELECT * FROM ih").df()
    # celkové r předmětu (každý nákup jednou, ne 6× přes nepřátele)
    it = con.execute("""
      SELECT x.item_id, sum(w.won - w.pre_wp) s, count(*) n
      FROM 'data/context/*.parquet' x JOIN 'data/purchase_wp/*.parquet' w USING (match_id, hero_id, item_id, t)
      WHERE x.t >= 300 GROUP BY 1
    """).df().set_index("item_id")
    item_mean = it.s / it.n
    tier_of = ih.groupby("item_id").tier.first()
    tier_mean = (it.assign(tier=tier_of).groupby("tier")[["s", "n"]].sum())
    tier_h = ih.groupby(["tier", "h"])[["s", "n"]].sum()

    ih["mean_ih"] = ih.s / ih.n
    ih["mean_i"] = item_mean.reindex(ih.item_id).to_numpy()
    # ostatní předměty tieru u hrdiny H a celkem (bez daného předmětu)
    th = tier_h.reindex(pd.MultiIndex.from_arrays([ih.tier, ih.h])).to_numpy()
    tt = tier_mean.reindex(ih.tier).to_numpy()
    ih["mean_oh"] = (th[:, 0] - ih.s) / (th[:, 1] - ih.n)
    ih["mean_o"] = (tt[:, 0] - item_mean.reindex(ih.item_id).to_numpy() * it.n.reindex(ih.item_id).to_numpy()) / \
                   (tt[:, 1] - it.n.reindex(ih.item_id).to_numpy())
    ih["delta"] = (ih.mean_ih - ih.mean_i) - (ih.mean_oh - ih.mean_o)

    # clusterovaná SE průměru r(předmět | H): rozptyl součtů po zápasech
    se = con.execute("""
      SELECT g.item_id, g.h, sum(power(g.s - g.n * a.mu, 2)) / power(sum(g.n), 2) var
      FROM g JOIN (SELECT item_id, h, sum(s) / sum(n) mu FROM g GROUP BY ALL) a USING (item_id, h)
      GROUP BY ALL
    """).df().set_index(["item_id", "h"])
    ih["se"] = np.sqrt(se["var"].reindex(pd.MultiIndex.from_arrays([ih.item_id, ih.h])).to_numpy())
    ih = ih[ih.n >= MIN_N].copy()
    ih["z"] = ih.delta / ih.se
    # empirický Bayes: tau² = var(delta) − průměr se²
    tau2 = max(float(np.var(ih.delta) - np.mean(ih.se ** 2)), 1e-8)
    ih["delta_shrunk"] = ih.delta * tau2 / (tau2 + ih.se ** 2)
    # Benjamini–Hochberg
    from scipy.stats import norm
    p = 2 * norm.sf(np.abs(ih.z))
    order = np.argsort(p)
    thr = 0.10 * np.arange(1, len(p) + 1) / len(p)
    passed = np.zeros(len(p), bool)
    ok = np.flatnonzero(p[order] <= thr)
    if len(ok):
        passed[order[: ok.max() + 1]] = True
    ih["fdr10"] = passed

    items = pd.read_csv(ROOT / "data/tags/items.csv").set_index("item_id")
    heroes = {h["id"]: h["name"] for h in requests.get("https://api.deadlock-api.com/v1/assets/heroes", timeout=60).json()}
    ih["item"] = items.name.reindex(ih.item_id).to_numpy()
    ih["enemy_hero"] = ih.h.map(heroes)
    out = ih[["item", "item_id", "tier", "enemy_hero", "h", "n", "m", "delta", "se", "z", "delta_shrunk", "fdr10"]]
    out = out.assign(delta_pb=100 * out.delta, se_pb=100 * out.se, delta_shrunk_pb=100 * out.delta_shrunk) \
             .drop(columns=["delta", "se", "delta_shrunk"]).rename(columns={"m": "n_matches", "h": "hero_id"})
    out.sort_values("delta_shrunk_pb", ascending=False).to_csv(ROOT / "reports/counter_matrix.csv", index=False)
    top = (out[out.fdr10 & (out.delta_shrunk_pb > 0)].sort_values("delta_shrunk_pb", ascending=False)
           .groupby("enemy_hero").head(5).sort_values(["enemy_hero", "delta_shrunk_pb"], ascending=[True, False]))
    top.to_csv(ROOT / "reports/counter_top.csv", index=False)
    print(f"{len(out):,} dvojic (n ≥ {MIN_N}), sd efektů (tau) {100 * np.sqrt(tau2):.2f} pb")
    print(f"|z| > 1,96: {np.mean(np.abs(out.z) > 1.96):.1%} (šum by dal 5 %), FDR 10 %: {out.fdr10.sum()} dvojic "
          f"({(out.fdr10 & (out.delta_pb > 0)).sum()} kladných)")
    print(top.head(40).to_string(index=False, float_format=lambda v: f"{v:.2f}"))


if __name__ == "__main__":
    main()
