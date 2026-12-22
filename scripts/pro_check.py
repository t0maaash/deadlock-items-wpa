"""Kontrola: souvisí to, co top hráči kupují proti nepříteli E, s přínosem předmětu pro výhru proti E?

Lift top hráčů (data/models/pro_counters.parquet) se zprůměruje přes jejich hrdiny (váha = nákupy) na úroveň
(předmět, nepřítel) a porovná s maticí protipředmětů z fáze 3 (reports/counter_matrix.csv: o kolik se WPA
předmětu změní, když nepřítel hraje E; všechny ranky). Vážená korelace (váha 1/SE²) a průměrný rozdíl WPA
v kvintilech liftu. Permutační test: lift zamíchaný mezi nepřáteli uvnitř předmětu.

    python scripts/pro_check.py [soubor.parquet] [--out reports/pro_check.csv]

Výstup: reports/pro_check.csv + výpis
"""
from __future__ import annotations

import pathlib

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]


def wcorr(x: np.ndarray, y: np.ndarray, w: np.ndarray) -> float:
    mx, my = np.average(x, weights=w), np.average(y, weights=w)
    return float(np.average((x - mx) * (y - my), weights=w) /
                 np.sqrt(np.average((x - mx) ** 2, weights=w) * np.average((y - my) ** 2, weights=w)))


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default=str(ROOT / "data/models/pro_counters.parquet"))
    ap.add_argument("--out", default=str(ROOT / "reports/pro_check.csv"))
    args = ap.parse_args()
    pro = pd.read_parquet(args.path)
    pro["ll"] = np.log(pro.lift)
    agg = pro.groupby(["item_id", "enemy_id"]).apply(
        lambda g: pd.Series({"log_lift": np.average(g.ll, weights=g.m_vs * g.rate_all + 1e-9),
                             "pro_buys": g.buys.sum()}), include_groups=False).reset_index()
    cm = pd.read_csv(ROOT / "reports/counter_matrix.csv").rename(columns={"hero_id": "enemy_id"})
    d = cm.merge(agg, on=["item_id", "enemy_id"])
    d = d[d.pro_buys >= 20]
    w = 1 / d.se_pb ** 2
    r = wcorr(d.log_lift.to_numpy(), d.delta_pb.to_numpy(), w.to_numpy())
    rng = np.random.default_rng(0)
    perm = []
    for _ in range(500):
        sh = d.groupby("item_id").log_lift.transform(lambda s: rng.permutation(s.to_numpy()))
        perm.append(wcorr(sh.to_numpy(), d.delta_pb.to_numpy(), w.to_numpy()))
    p = float(np.mean(np.abs(perm) >= abs(r)))
    d["q"] = pd.qcut(d.log_lift, 5, labels=False)
    q = d.groupby("q").apply(lambda g: pd.Series({
        "lift": float(np.exp(g.log_lift.mean())),
        "wpa_delta_pb": float(np.average(g.delta_pb, weights=1 / g.se_pb ** 2)),
        "se_pb": float(np.sqrt(1 / (1 / g.se_pb ** 2).sum())), "n": len(g)}), include_groups=False)
    q.to_csv(args.out)
    print(f"{len(d):,} dvojic předmět × nepřítel (s ≥ 20 nákupy top hráčů)")
    print(f"vážená korelace ln(lift top hráčů) ~ změna WPA proti nepříteli: {r:+.3f} (permutační p = {p:.3f})")
    print(q.to_string(float_format=lambda v: f"{v:.3f}"))


if __name__ == "__main__":
    main()
