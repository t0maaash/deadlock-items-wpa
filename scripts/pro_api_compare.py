"""Úplná data z API: nákupy hráčů Ascendant/Eternus vs. všechny nákupy v zápasech Ascendant+ (párové porovnání).

Obě varianty na stejných trojicích hrdina × nepřítel × předmět, zprůměrované na předmět × nepřítel jako v pro_check.py
a porovnané s reports/counter_matrix.csv. Bootstrap převzorkuje předměty (2000×), sklon = pb WPA na jednotku ln(lift).

    python scripts/pro_api_compare.py      -> reports/pro_api_compare.csv
"""
from __future__ import annotations

import pathlib

import numpy as np
import pandas as pd

from pro_check import wcorr

ROOT = pathlib.Path(__file__).resolve().parents[1]
KEY = ["hero_id", "enemy_id", "item_id"]


def slope(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> float:
    mx, my = np.average(x, weights=w), np.average(y, weights=w)
    return float(np.sum(w * (x - mx) * (y - my)) / np.sum(w * (x - mx) ** 2))


def main() -> None:
    cols = [*KEY, "m_vs", "buys", "rate_all", "lift"]
    p = pd.read_parquet(ROOT / "data/pro/pro_counters_players.parquet")[cols]
    m = pd.read_parquet(ROOT / "data/pro/pro_counters_matches.parquet")[cols]
    j = p.merge(m, on=KEY, suffixes=("_p", "_m"))
    print(f"trojic: hráči {len(p):,}, zápasy {len(m):,}, společných {len(j):,}")
    print(f"her na dvojici (medián): {j.m_vs_p.median():.0f} / {j.m_vs_m.median():.0f}; "
          f"korelace ln(lift) {np.corrcoef(np.log(j.lift_p), np.log(j.lift_m))[0, 1]:.2f}; "
          f"lift >= 1.3: {(j.lift_p >= 1.3).sum():,} / {(j.lift_m >= 1.3).sum():,}, "
          f"obě {((j.lift_p >= 1.3) & (j.lift_m >= 1.3)).sum():,}")
    for s in "pm":
        j[f"w_{s}"] = j[f"m_vs_{s}"] * j[f"rate_all_{s}"] + 1e-9
        j[f"x_{s}"] = np.log(j[f"lift_{s}"]) * j[f"w_{s}"]
    a = j.groupby(["item_id", "enemy_id"])[["w_p", "x_p", "w_m", "x_m", "buys_p", "buys_m"]].sum().reset_index()
    a["players"], a["matches"] = a.x_p / a.w_p, a.x_m / a.w_m
    cm = pd.read_csv(ROOT / "reports/counter_matrix.csv").rename(columns={"hero_id": "enemy_id"})
    d = cm.merge(a, on=["item_id", "enemy_id"])
    d = d[(d.buys_p >= 20) & (d.buys_m >= 20)]
    y, w = d.delta_pb.to_numpy(), (1 / d.se_pb ** 2).to_numpy()
    x = {k: d[k].to_numpy() for k in ("players", "matches")}
    code, items = pd.factorize(d.item_id)
    rng = np.random.default_rng(0)
    bs = []
    for _ in range(2000):
        wb = w * np.bincount(rng.integers(0, len(items), len(items)), minlength=len(items))[code]
        r = {f"corr {k}": wcorr(v, y, wb) for k, v in x.items()} | {f"slope {k}": slope(v, y, wb) for k, v in x.items()}
        bs.append(r)
    bs = pd.DataFrame(bs)
    pt = {f"corr {k}": wcorr(v, y, w) for k, v in x.items()} | {f"slope {k}": slope(v, y, w) for k, v in x.items()}
    bs["corr players - matches"] = bs["corr players"] - bs["corr matches"]
    pt["corr players - matches"] = pt["corr players"] - pt["corr matches"]
    out = pd.DataFrame([{"metric": k, "value": v, "lo": bs[k].quantile(.025), "hi": bs[k].quantile(.975)}
                        for k, v in pt.items()])
    out.to_csv(ROOT / "reports/pro_api_compare.csv", index=False)
    print(f"{len(d):,} dvojic předmět × nepřítel\n{out.round(3).to_string(index=False)}")
    print(f"podíl bootstrapů, kde jsou hráči lepší: {(bs['corr players - matches'] > 0).mean():.3f}")


if __name__ == "__main__":
    main()
