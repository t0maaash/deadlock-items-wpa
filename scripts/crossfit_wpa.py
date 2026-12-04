"""Cross-fitting modelu WP a WPA ze všech nákupů (fáze 3–4).

Postup:
  1. Zápasy se rozdělí do K foldů (hash match_id).
  2. Pro každý fold k: model se trénuje na tréninkových stavech ostatních foldů a predikuje
     (a) tréninkové stavy foldu k (out-of-fold -> kalibrace), (b) stavy všech nákupů ve foldu k (pre-buy WP).
     Síla hrdinů (vyhlazený WR hrdiny) se počítá jen z trénovacích foldů.
     Složení týmů: pro každého hrdinu příznak hc_<id> = +1 (ve vlastním týmu), −1 (u soupeře), 0 (nehraje),
     takže model může naučit i interakce hrdiny se stavem (např. comeback potenciál, škálování).
  3. WPA předmětu = mean(won − pre_wp) přes nákupy; SE cluster-robustní po zápasech.

    python scripts/crossfit_wpa.py [--folds 5] [--no-hero-comp]

Výstupy: data/purchase_wp/*.parquet, data/oof/*.parquet, reports/wpa_items.csv, reports/calibration.csv, reports/reliability.csv
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import time

import duckdb
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

BASE_FEATURES = [
    "t", "nw_own", "nw_enemy", "items_own", "items_enemy", "kills_own", "kills_enemy",
    "dead_own", "dead_enemy", "mid_own", "mid_enemy", "since_mid_own", "since_mid_enemy",
    "obj_t1_own", "obj_t1_enemy", "obj_t2_own", "obj_t2_enemy", "obj_bb_own", "obj_bb_enemy",
    "obj_sg_own", "obj_sg_enemy", "obj_ti_own", "obj_ti_enemy", "since_snap_s",
    "badge_own", "badge_enemy",
]
DERIVED = ["nw_lead", "items_lead", "kills_lead", "badge_lead", "hero_own", "hero_enemy", "hero_lead"]
FEATURES = BASE_FEATURES + DERIVED
PRIOR_GAMES = 200  # vyhlazení WR hrdiny k 50 %


def logit(p: np.ndarray) -> np.ndarray:
    return np.log(p / (1 - p))


def hero_strength(mh: pd.DataFrame, train_matches: np.ndarray) -> pd.DataFrame:
    """Síla týmu = průměrný logit vyhlazeného WR hrdinů; WR hrdinů jen z trénovacích zápasů."""
    tr = mh[mh["match_id"].isin(train_matches)]
    h = tr.groupby("hero_id")["won"].agg(["sum", "count"])
    wr = (h["sum"] + PRIOR_GAMES * 0.5) / (h["count"] + PRIOR_GAMES)
    s = mh.assign(hl=logit(mh["hero_id"].map(wr).fillna(0.5).to_numpy()))
    return s.groupby(["match_id", "team"])["hl"].mean().unstack("team").rename(columns={"Team0": "h0", "Team1": "h1"})


def hero_comp(mh: pd.DataFrame) -> pd.DataFrame:
    """Matice zápas × hrdina z pohledu Team0: +1 Team0, −1 Team1, 0 nehraje."""
    sign = np.where(mh["team"] == "Team0", 1, -1)
    c = mh.assign(s=sign).pivot_table(index="match_id", columns="hero_id", values="s", aggfunc="sum", fill_value=0)
    c.columns = [f"hc_{h}" for h in c.columns]
    return c.astype("int8")


def add_features(df: pd.DataFrame, hs: pd.DataFrame, comp: pd.DataFrame | None = None) -> pd.DataFrame:
    df["nw_lead"] = df["nw_own"] - df["nw_enemy"]
    df["items_lead"] = df["items_own"] - df["items_enemy"]
    df["kills_lead"] = df["kills_own"] - df["kills_enemy"]
    df["badge_lead"] = df["badge_own"] - df["badge_enemy"]
    j = hs.reindex(df["match_id"].to_numpy())
    own_is0 = (df["team"] == "Team0").to_numpy()
    h0, h1 = j["h0"].to_numpy(), j["h1"].to_numpy()
    df["hero_own"] = np.where(own_is0, h0, h1)
    df["hero_enemy"] = np.where(own_is0, h1, h0)
    df["hero_lead"] = df["hero_own"] - df["hero_enemy"]
    if comp is not None:
        m = comp.reindex(df["match_id"].to_numpy()).fillna(0).to_numpy(dtype="int8")
        m = m * np.where(own_is0, 1, -1).astype("int8")[:, None]
        df = pd.concat([df.reset_index(drop=True), pd.DataFrame(m, columns=comp.columns)], axis=1)
    return df


def ece(p: np.ndarray, y: np.ndarray, m: int = 20) -> float:
    bins = np.minimum((p * m).astype(int), m - 1)
    return float(sum((bins == b).mean() * abs(y[bins == b].mean() - p[bins == b].mean())
                     for b in range(m) if (bins == b).any()))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--batch", type=int, default=2_000_000)
    ap.add_argument("--no-hero-comp", action="store_true", help="bez příznaků složení týmů (verze v1)")
    args = ap.parse_args()
    K = args.folds
    t0 = time.time()
    con = duckdb.connect()
    con.execute("SET memory_limit='6GB'; SET temp_directory='data/duckdb_tmp'")

    fold_sql = f"hash(match_id) % {K}"
    tr = con.sql(f"SELECT *, {fold_sql} AS fold FROM 'data/states/train/*.parquet'").df()
    mh = con.sql("SELECT * FROM 'data/states/heroes/*.parquet'").df()
    comp = None if args.no_hero_comp else hero_comp(mh)
    feats = FEATURES + ([] if comp is None else list(comp.columns))
    print(f"příznaků: {len(feats)}")
    print(f"tréninkových stavů: {len(tr):,}, zápasů: {tr['match_id'].nunique():,} ({time.time() - t0:.0f} s)")

    oof = []
    out_dir = pathlib.Path("data/purchase_wp")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    oof_dir = pathlib.Path("data/oof")   # out-of-fold predikce tréninkových stavů (pro placebo test)
    oof_dir.mkdir(parents=True, exist_ok=True)
    reader_con = duckdb.connect()
    reader_con.execute("SET memory_limit='3GB'; SET temp_directory='data/duckdb_tmp'")
    for k in range(K):
        train_matches = tr.loc[tr["fold"] != k, "match_id"].unique()
        hs = hero_strength(mh, train_matches)
        trk = add_features(tr[tr["fold"] != k].copy(), hs, comp)
        model = HistGradientBoostingClassifier(max_iter=500, learning_rate=0.05, max_leaf_nodes=63,
                                               l2_regularization=1.0, early_stopping=True,
                                               validation_fraction=0.1, random_state=k)
        model.fit(trk[feats], trk["won"])
        tek = add_features(tr[tr["fold"] == k].copy(), hs, comp)
        tek["p"] = model.predict_proba(tek[feats])[:, 1]
        oof.append(tek[["match_id", "t", "won", "p", "match_mode"]])
        tek[["match_id", "team", "t", "won", "p"]].assign(fold=k).to_parquet(oof_dir / f"fold{k}.parquet", index=False)
        del trk

        reader = reader_con.sql(
            f"SELECT * FROM 'data/states/purchase/*.parquet' WHERE {fold_sql} = {k}"
        ).to_arrow_reader(args.batch)
        n_k = 0
        for i, rb in enumerate(reader):
            pb = add_features(rb.to_pandas(), hs, comp)
            pb["pre_wp"] = model.predict_proba(pb[feats])[:, 1]
            pb["fold"] = k
            pb[["match_id", "team", "hero_id", "item_id", "name", "tier", "slot", "t", "badge_own", "won",
                "pre_wp", "fold"]].to_parquet(out_dir / f"fold{k}_{i:03d}.parquet", index=False)
            n_k += len(pb)
            del pb
        print(f"fold {k + 1}/{K}: model {model.n_iter_} iterací, {n_k:,} nákupů ({time.time() - t0:.0f} s)")

    con.execute(f"CREATE VIEW pwp AS SELECT * FROM '{out_dir.as_posix()}/*.parquet'")

    # Kalibrace out-of-fold
    o = pd.concat(oof)
    y, p = o["won"].to_numpy(), o["p"].to_numpy()
    print(f"\nOut-of-fold: {len(o):,} stavů | accuracy {((p > .5) == y).mean():.3f} | ECE {ece(p, y) * 100:.2f} % "
          f"| log-loss {-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)):.4f}")
    rows = []
    for lo in range(0, 60, 10):
        m = (o["t"] >= lo * 60) & (o["t"] < (lo + 10) * 60)
        if m.sum() > 1000:
            rows.append({"od_min": lo, "do_min": lo + 10, "n": int(m.sum()),
                         "accuracy": ((p[m] > .5) == y[m]).mean(), "ece": ece(p[m], y[m])})
    for mode in ("Ranked", "Unranked"):
        m = (o["match_mode"] == mode).to_numpy()
        rows.append({"od_min": mode, "n": int(m.sum()), "accuracy": ((p[m] > .5) == y[m]).mean(), "ece": ece(p[m], y[m])})
    cal = pd.DataFrame(rows)
    print(cal.round(4).to_string(index=False))
    cal.to_csv("reports/calibration.csv", index=False)
    bins = np.minimum((p * 20).astype(int), 19)
    rel = pd.DataFrame({"bin": bins, "p": p, "y": y}).groupby("bin").agg(n=("y", "size"), mean_p=("p", "mean"),
                                                                        win_rate=("y", "mean"))
    rel.to_csv("reports/reliability.csv")

    # WPA po předmětech (cluster-robustní SE po zápasech)
    wpa = con.sql("""
    WITH r AS (SELECT tier, name, slot, match_id, sum(won - pre_wp) rs, count(*) c, sum(won) w, sum(pre_wp) pw, sum(t) st
               FROM pwp GROUP BY ALL)
    SELECT tier, name, slot, sum(c) AS buys, count(*) AS matches,
           round(sum(w) / sum(c) * 100, 2) AS win_rate,
           round(sum(pw) / sum(c) * 100, 2) AS pre_buy_wp,
           round(sum(rs) / sum(c) * 100, 2) AS wpa,
           round(sqrt(sum(rs * rs)) / sum(c) * 100, 2) AS se,
           round(sum(st) / sum(c) / 60, 1) AS avg_min
    FROM r GROUP BY ALL ORDER BY tier, wpa DESC
    """).df()
    wpa["wpa_low"] = (wpa["wpa"] - 1.96 * wpa["se"]).round(2)
    wpa["wpa_high"] = (wpa["wpa"] + 1.96 * wpa["se"]).round(2)
    wpa["significant"] = (wpa["wpa_low"] > 0) | (wpa["wpa_high"] < 0)
    wpa.to_csv("reports/wpa_items.csv", index=False)
    pd.set_option("display.width", 220)
    for tier in (1, 2, 3, 4):
        d = wpa[(wpa["tier"] == tier) & (wpa["buys"] >= 1000)]
        print(f"\nTier {tier}: {len(d)} předmětů, významných {int(d['significant'].sum())}")
        print(d.head(6).to_string(index=False))
        print("  …")
        print(d.tail(4).to_string(index=False, header=False))
    print("\nPrůměrné WPA přes nákupy podle tieru:")
    print(con.sql("SELECT tier, count(*) n, round(avg(won)*100,2) wr, round(avg(pre_wp)*100,2) pre_wp, "
                  "round(avg(won-pre_wp)*100,2) wpa FROM pwp GROUP BY 1 ORDER BY 1"))
    print(f"hotovo za {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
