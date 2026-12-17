"""Fáze 4: test shody rysů živého poradce (src/advisor.py) s rysy, na kterých se trénoval kontextový model.

Z dat zápasu se složí „živý“ stav 12 hráčů v čase nákupu (net worth interpolovaný, K/D/A, level a
poškození z posledního snímku, předměty v ruce) a rysy z advisor.context se porovnají s
context_model.load pro stejné nákupy. pre_wp se předává z tréninku (živý WP model se testuje zvlášť).

    python scripts/test_advisor_parity.py [--matches 40]
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import duckdb
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import advisor  # noqa: E402
import context_model  # noqa: E402

RAW = sorted((ROOT / "data/raw").glob("*.parquet"))[0]


def last_at(ts: np.ndarray, vals: np.ndarray, t: float) -> float:
    """Hodnota z posledního snímku ≤ t (se syntetickým snímkem 0 v t = 0)."""
    i = np.searchsorted(ts, t, side="right") - 1
    return float(vals[i]) if i >= 0 else 0.0


def player_state(p: dict, t: int) -> tuple[dict, float]:
    ts = np.r_[0, np.asarray(p["stats.time_stamp_s"], float)]
    col = lambda k: np.r_[0, np.asarray(p[f"stats.{k}"], float)]  # noqa: E731
    nw = col("net_worth")
    i = np.searchsorted(ts, t, side="right") - 1
    if i + 1 < len(ts) and ts[i + 1] > ts[i]:
        nw_t = nw[i] + (t - ts[i]) / (ts[i + 1] - ts[i]) * (nw[i + 1] - nw[i])
    else:
        nw_t = nw[i]
    items = [int(it) for it, b, s in zip(p["items.item_id"], p["items.game_time_s"], p["items.sold_time_s"])
             if 0 < b <= t and (s == 0 or s > t)]
    st = {"account_id": int(p["account_id"]), "team": 2 if p["team"] == "Team0" else 3, "hero_id": int(p["hero_id"]),
          "net_worth": float(nw_t), "kills": last_at(ts, col("kills"), t), "deaths": last_at(ts, col("deaths"), t),
          "assists": last_at(ts, col("assists"), t), "level": last_at(ts, col("level"), t),
          "hero_damage": last_at(ts, col("player_damage"), t), "items": items}
    return st, last_at(ts, col("player_damage"), t - 300)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--matches", type=int, default=40)
    args = ap.parse_args()
    a = advisor.load_assets()
    con = duckdb.connect()
    mids = [r[0] for r in con.execute(f"""
      SELECT match_id FROM '{RAW.as_posix()}' GROUP BY 1 HAVING count(*) = 12 ORDER BY hash(match_id) LIMIT {args.matches}
    """).fetchall()]
    ids = ", ".join(map(str, mids))
    ref = context_model.load(con, 0, where=f"x.match_id IN ({ids})")
    acc = con.execute(f"SELECT match_id, hero_id, account_id FROM '{RAW.as_posix()}' WHERE match_id IN ({ids})").df()
    ref = ref.merge(acc, on=["match_id", "hero_id"])
    raw = con.execute(f"SELECT * FROM '{RAW.as_posix()}' WHERE match_id IN ({ids})").df()
    rows = []
    for mid, g in ref.groupby("match_id"):
        rp = raw[raw.match_id == mid].to_dict("records")
        for r in g.sample(min(15, len(g)), random_state=0).itertuples():
            players, dmg_old = [], {}
            for p in rp:
                st, d5 = player_state(p, int(r.t))
                players.append(st)
                dmg_old[st["account_id"]] = d5
            c = advisor.context(a, players, int(r.account_id), float(r.t), dmg_old, pre_wp=float(r.pre_wp))
            for col in a.ctx_cols:
                rows.append({"col": col, "live": c[col], "train": getattr(r, col)})
    d = pd.DataFrame(rows)
    d["diff"] = (d.live.astype(float) - d.train.astype(float)).abs()
    both_nan = d.live.isna() & d.train.isna()
    d.loc[both_nan, "diff"] = 0.0
    s = d.groupby("col").agg(max_diff=("diff", "max"), n_mismatch=("diff", lambda x: int((x > 1e-4).sum())),
                             n=("diff", "size"))
    print(f"{d.groupby('col').size().iloc[0]} nákupů z {len(mids)} zápasů")
    print(s.sort_values("max_diff", ascending=False).to_string())
    bad = s[s.n_mismatch > 0]
    print("SHODA: všechny rysy sedí" if bad.empty else f"NESHODA v {len(bad)} rysech")


if __name__ == "__main__":
    main()
