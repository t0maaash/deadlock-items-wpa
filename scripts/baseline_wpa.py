"""Baseline: model WP z rekonstruovaného stavu + WPA předmětů (náhled fáze 3–4).

- Model: HistGradientBoostingClassifier na data/states/train/*.parquet, split podle zápasů (80/20).
- Hodnocení: accuracy a ECE (M = 20 košů) celkově a po časových pásmech, jako Jalovaara 2024.
- WPA: pro každý nákup pre_wp = model(stav v t−1 z pohledu kupujícího); WPA = WR − mean(pre_wp).
  Nákupy se hodnotí jen ze zápasů testovací sady (model je neviděl).

    python scripts/baseline_wpa.py
"""
from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

FEATURES = [
    "t", "nw_own", "nw_enemy", "items_own", "items_enemy", "kills_own", "kills_enemy",
    "dead_own", "dead_enemy", "mid_own", "mid_enemy", "since_mid_own", "since_mid_enemy",
    "obj_t1_own", "obj_t1_enemy", "obj_t2_own", "obj_t2_enemy", "obj_bb_own", "obj_bb_enemy",
    "obj_sg_own", "obj_sg_enemy", "obj_ti_own", "obj_ti_enemy", "since_snap_s",
    "nw_lead", "items_lead", "kills_lead",
]


def add_derived(df: pd.DataFrame) -> pd.DataFrame:
    df["nw_lead"] = df["nw_own"] - df["nw_enemy"]
    df["items_lead"] = df["items_own"] - df["items_enemy"]
    df["kills_lead"] = df["kills_own"] - df["kills_enemy"]
    return df


def ece(p: np.ndarray, y: np.ndarray, m: int = 20) -> float:
    bins = np.minimum((p * m).astype(int), m - 1)
    tot = 0.0
    for b in range(m):
        mask = bins == b
        if mask.any():
            tot += mask.sum() / len(p) * abs(y[mask].mean() - p[mask].mean())
    return tot


def main() -> None:
    con = duckdb.connect()
    tr = add_derived(con.sql("SELECT * FROM 'data/states/train/*.parquet'").df())
    matches = tr["match_id"].unique()
    rng = np.random.default_rng(42)
    test_matches = set(rng.choice(matches, size=len(matches) // 5, replace=False))
    is_test = tr["match_id"].isin(test_matches)

    model = HistGradientBoostingClassifier(max_iter=400, learning_rate=0.05, max_leaf_nodes=63,
                                           l2_regularization=1.0, random_state=42)
    model.fit(tr.loc[~is_test, FEATURES], tr.loc[~is_test, "won"])
    te = tr.loc[is_test].copy()
    te["p"] = model.predict_proba(te[FEATURES])[:, 1]
    y, p = te["won"].to_numpy(), te["p"].to_numpy()
    print(f"Test: {len(te):,} stavů | accuracy {((p > .5) == y).mean():.3f} | ECE {ece(p, y) * 100:.2f} %")
    print("Po pásmech (min): accuracy / ECE")
    for lo in range(0, 50, 10):
        msk = (te["t"] >= lo * 60) & (te["t"] < (lo + 10) * 60)
        if msk.sum() > 1000:
            print(f"  [{lo:2d},{lo + 10:2d}) n={msk.sum():6,}  acc {((p[msk] > .5) == y[msk]).mean():.3f}  "
                  f"ECE {ece(p[msk], y[msk]) * 100:.2f} %")

    # WPA na nákupech z testovacích zápasů
    pu = con.sql("SELECT * FROM 'data/states/purchase/*.parquet'").df()
    pu = add_derived(pu[pu["match_id"].isin(test_matches)].copy())
    pu["pre_wp"] = model.predict_proba(pu[FEATURES])[:, 1]
    g = (pu.groupby(["tier", "name"])
           .agg(n=("won", "size"), wr=("won", "mean"), pre_buy_wp=("pre_wp", "mean"), med_min=("t", "median"))
           .reset_index())
    g["wpa"] = (g["wr"] - g["pre_buy_wp"]) * 100
    g["se"] = np.sqrt(g["wr"] * (1 - g["wr"]) / g["n"]) * 100   # horní odhad (ignoruje redukci rozptylu pre_wp)
    g[["wr", "pre_buy_wp"]] *= 100
    g["med_min"] /= 60
    g = g[g["n"] >= 1000].round(2)
    pd.set_option("display.width", 200)
    for tier in (3, 4):
        print(f"\nTier {tier} (testovací zápasy, n ≥ 1000), seřazeno podle WPA:")
        print(g[g["tier"] == tier].sort_values("wpa", ascending=False).to_string(index=False))
    print("\nPrůměrné WPA přes nákupy podle tieru (vážené počtem):")
    for tier, d in pu.groupby("tier"):
        print(f"  tier {tier}: WR {d['won'].mean() * 100:.2f}  pre-buy WP {d['pre_wp'].mean() * 100:.2f}  "
              f"WPA {(d['won'].mean() - d['pre_wp'].mean()) * 100:+.2f} pb  (n={len(d):,})")
    g.to_csv("reports/baseline_wpa_items.csv", index=False)


if __name__ == "__main__":
    main()
