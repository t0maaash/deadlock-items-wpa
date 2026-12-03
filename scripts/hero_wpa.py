"""WPA předmětů po hrdinech se shrinkage (empirický Bayes) – navazuje na crossfit_wpa.py.

Postup:
  1. Pro každou dvojici (hrdina h, předmět i): surové WPA_hi = mean(won − pre_wp), SE cluster-robustní po zápasech.
     Model WP vidí hrdiny jen přes průměrnou sílu týmu, takže u některých hrdinů je průměrné reziduum ≠ 0
     (např. McGinnis +4,5 pb u všech předmětů). To je chyba modelu, ne efekt předmětů -> odečte se
     offset hrdiny o_h = mean(won − pre_wp) přes všechny jeho nákupy: WPA_hi(adj) = WPA_hi − o_h.
  2. Heterogenita předmětu mezi hrdiny: DerSimonian–Laird τ²_i (rozptyl skutečného WPA mezi hrdiny po odečtení šumu)
     a Cochranovo Q (test, zda efekt předmětu závisí na hrdinovi).
  3. Shrinkage: WPA*_hi = WPA_i + B_hi · (WPA_hi − WPA_i), B_hi = τ²_i / (τ²_i + SE²_hi).
     Málo nákupů -> výsledek blízko celkového WPA předmětu; hodně nákupů -> blízko surového WPA na hrdinovi.
  4. Relativní WPA = WPA*_hi − vážený průměr WPA* hrdiny v daném tieru
     (co hráč na tomto hrdinovi získá oproti průměrné jiné volbě stejného tieru; ruší i případnou chybu modelu na hrdinovi).

    python scripts/hero_wpa.py [--min-buys 300]

Vstup: data/purchase_wp/*.parquet. Výstupy: reports/hero_wpa.csv, reports/hero_wpa_heterogeneity.csv
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import duckdb
import numpy as np
import pandas as pd
from scipy import stats

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import lake  # noqa: E402


def hero_names() -> dict[int, str]:
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs;")
    lake.create_views(con)
    return dict(con.sql("SELECT id, name FROM assets.heroes").fetchall())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-buys", type=int, default=300)
    args = ap.parse_args()

    con = duckdb.connect()
    con.execute("SET memory_limit='8GB'; SET temp_directory='data/duckdb_tmp'")
    g = con.sql("""
    WITH r AS (
      SELECT hero_id, tier, name, match_id, sum(won - pre_wp) rs, count(*) c, sum(won) w, sum(pre_wp) pw
      FROM 'data/purchase_wp/*.parquet' GROUP BY ALL
    )
    SELECT hero_id, tier, name, sum(c) buys, count(*) matches,
           sum(w) / sum(c) win_rate, sum(pw) / sum(c) pre_buy_wp,
           sum(rs) / sum(c) wpa, sqrt(sum(rs * rs)) / sum(c) se
    FROM r GROUP BY ALL
    """).df()
    off = con.sql("SELECT hero_id, avg(won - pre_wp) hero_offset FROM 'data/purchase_wp/*.parquet' GROUP BY 1").df()
    g = g.merge(off, on="hero_id")
    g["wpa_raw"] = g["wpa"]
    g["wpa"] = g["wpa_raw"] - g["hero_offset"]
    names = hero_names()
    g["hero"] = g["hero_id"].map(names).fillna(g["hero_id"].astype(str))

    # celkové WPA předmětu (ze všech hrdinů)
    item = g.groupby(["tier", "name"]).apply(
        lambda d: pd.Series({"item_wpa": np.average(d["wpa"], weights=d["buys"]), "item_buys": d["buys"].sum()}),
        include_groups=False).reset_index()
    g = g.merge(item, on=["tier", "name"])
    g = g[(g["buys"] >= args.min_buys) & (g["se"] > 0)].copy()

    # DerSimonian–Laird po předmětech
    het = []
    for (tier, name), d in g.groupby(["tier", "name"]):
        k = len(d)
        if k < 3:
            continue
        w = 1 / d["se"] ** 2
        mu = np.sum(w * d["wpa"]) / w.sum()
        q = float(np.sum(w * (d["wpa"] - mu) ** 2))
        tau2 = max(0.0, (q - (k - 1)) / (w.sum() - (w ** 2).sum() / w.sum()))
        het.append({"tier": tier, "name": name, "heroes": k, "item_buys": int(d["buys"].sum()),
                    "item_wpa": d["item_wpa"].iloc[0] * 100, "tau": np.sqrt(tau2) * 100, "Q": q,
                    "p_heterogeneity": stats.chi2.sf(q, k - 1)})
    het = pd.DataFrame(het)
    g = g.merge(het[["tier", "name", "tau"]], on=["tier", "name"], how="left")
    tau2 = (g["tau"].fillna(0) / 100) ** 2
    g["shrink_B"] = tau2 / (tau2 + g["se"] ** 2)
    g["wpa_shrunk"] = g["item_wpa"] + g["shrink_B"] * (g["wpa"] - g["item_wpa"])

    # relativně k ostatním předmětům stejného tieru na tomtéž hrdinovi
    hb = g.groupby(["hero_id", "tier"]).apply(lambda d: np.average(d["wpa_shrunk"], weights=d["buys"]),
                                              include_groups=False).rename("hero_tier_mean").reset_index()
    g = g.merge(hb, on=["hero_id", "tier"])
    g["wpa_rel"] = g["wpa_shrunk"] - g["hero_tier_mean"]
    g["rank_in_hero_tier"] = g.groupby(["hero_id", "tier"])["wpa_rel"].rank(ascending=False).astype(int)

    pct = ["win_rate", "pre_buy_wp", "wpa_raw", "hero_offset", "wpa", "se", "item_wpa", "wpa_shrunk", "hero_tier_mean", "wpa_rel"]
    g[pct] = g[pct] * 100
    g["wpa_low"] = g["wpa"] - 1.96 * g["se"]
    g["wpa_high"] = g["wpa"] + 1.96 * g["se"]
    cols = ["hero", "hero_id", "tier", "name", "buys", "matches", "win_rate", "pre_buy_wp", "wpa_raw", "hero_offset",
            "wpa", "se", "wpa_low",
            "wpa_high", "item_wpa", "tau", "shrink_B", "wpa_shrunk", "hero_tier_mean", "wpa_rel", "rank_in_hero_tier"]
    g = g[cols].sort_values(["hero", "tier", "rank_in_hero_tier"]).round(3)
    g.to_csv("reports/hero_wpa.csv", index=False)
    # celkové WPA předmětu očištěné o offset hrdinů (ze všech dvojic, i pod --min-buys)
    adj = con.sql("""
    WITH o AS (SELECT hero_id, avg(won - pre_wp) off FROM 'data/purchase_wp/*.parquet' GROUP BY 1),
    r AS (SELECT tier, name, slot, match_id, sum(won - pre_wp - o.off) rs, sum(won - pre_wp) rr, count(*) c
          FROM 'data/purchase_wp/*.parquet' JOIN o USING (hero_id) GROUP BY ALL)
    SELECT tier, name, slot, sum(c) buys, round(sum(rr) / sum(c) * 100, 2) wpa_unadjusted,
           round(sum(rs) / sum(c) * 100, 2) wpa, round(sqrt(sum(rs * rs)) / sum(c) * 100, 2) se
    FROM r GROUP BY ALL ORDER BY tier, wpa DESC
    """).df()
    adj["wpa_low"] = (adj["wpa"] - 1.96 * adj["se"]).round(2)
    adj["wpa_high"] = (adj["wpa"] + 1.96 * adj["se"]).round(2)
    adj["significant"] = (adj["wpa_low"] > 0) | (adj["wpa_high"] < 0)
    adj.to_csv("reports/wpa_items_hero_adjusted.csv", index=False)
    het = het.sort_values("tau", ascending=False).round(4)
    het.to_csv("reports/hero_wpa_heterogeneity.csv", index=False)

    pd.set_option("display.width", 220)
    print(f"dvojic hrdina×předmět (≥ {args.min_buys} nákupů): {len(g):,}, hrdinů {g['hero'].nunique()}")
    print(f"předmětů s významnou heterogenitou (p<0.01): {(het['p_heterogeneity'] < 0.01).sum()} z {len(het)}")
    print("\nNejvíc na hrdinovi závislé předměty (τ = sm. odchylka skutečného WPA mezi hrdiny, pb):")
    print(het.head(15).to_string(index=False))
    print("\nNejméně závislé:")
    print(het.tail(8).to_string(index=False))
    print("\nOffset hrdinů (průměrné reziduum modelu, pb):")
    print(g.groupby("hero")["hero_offset"].first().sort_values().round(2).to_string())
    print("\nNejvětší rozdíly shrunk WPA na hrdinovi vs. celkové WPA předmětu:")
    g["delta"] = g["wpa_shrunk"] - g["item_wpa"]
    show = ["hero", "tier", "name", "buys", "wpa", "se", "item_wpa", "wpa_shrunk", "wpa_rel"]
    print(g.sort_values("delta", ascending=False)[show].head(12).to_string(index=False))
    print(g.sort_values("delta")[show].head(12).to_string(index=False))


if __name__ == "__main__":
    main()
