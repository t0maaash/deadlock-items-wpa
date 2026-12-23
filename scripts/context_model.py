"""Fáze 3 živého poradce: kontextový model přínosu předmětu + validace (PLAN_LIVE.md, oddíly 2 a 3).

Model: reziduum nákupu r = won − pre_wp (už očištěné o stav hry modelem WP) se predikuje z
(předmět × kontext) gradient boostingem → E[r | předmět, kontext] = kontextové WPA (R-learner).
Cross-fitting po zápasech (stejné foldy jako model WP), trénuje se na vzorku zápasů.

Validace na odložených foldech:
 1. backtest top-3: pro každý testovací nákup se seřadí kandidáti (předměty stejného tieru, které hráč
    ještě nemá) a sleduje se, jestli nákupy v top 3 doporučení mají vyšší reziduum než ostatní nákupy
    ve stejném stratu (hrdina × tier × 5 min × koš pre-WP). SE bootstrapem přes zápasy.
 2. baseline: náhodně, nejčastější nákup, globální WPA, WPA po hrdinech (vše jen z trénovacích foldů).
 3. placebo kontextu: model natrénovaný na kontextu zamíchaném uvnitř strat – přínos kontextu má zmizet.
 5. kalibrace: predikce pro koupený předmět v decilech vs. skutečné reziduum; navíc přírůstek kontextu
    (predikce − WPA po hrdinech) vs. (r − WPA po hrdinech).

    python scripts/context_model.py [--sample-pct 25] [--test-per-fold 150000]

Výstupy: reports/context_backtest.csv, reports/context_calibration.csv, data/models/context_hgb.joblib
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

import duckdb
import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

ROOT = pathlib.Path(__file__).resolve().parents[1]
ITEM_TAGS = ("bullet_resist", "spirit_resist", "health", "barrier", "anti_cc", "anti_death", "anti_heal", "shred",
             "cc", "damage_penalty", "sustain", "mobility", "invis", "weapon_dmg", "spirit_dmg", "cooldown", "active")
EN_TAGS = ("sustain", "cc", "anti_heal", "anti_cc", "shred", "bullet_resist", "spirit_resist", "barrier", "invis")
CTX = ["t", "pre_wp", "nw_lead", "my_nw_share", "my_vs_top_nw", "my_k", "my_d", "my_a", "my_lvl",
       "my_weapon_share", "my_spirit_share", "n_owned", "top_nw_share", "top_k", "top_dmg_share",
       "en_weapon_share", "en_spirit_share", "en_vitality_share", "al_weapon_share", "al_spirit_share",
       "en_heal", "en_hard_cc", "en_soft_cc", "en_hero_spirit", "top_nw_spirit", "top_nw_heal", "top_nw_cc",
       "my_hero_spirit"] + [f"en_tg_{t}_share" for t in EN_TAGS]
TOP_K = 3
COMBO_W = {"hero": 0.48, "ctx": 1.05}
N_BOOT = 200
SEED = 0


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load(con: duckdb.DuckDBPyConnection, pct: int, where: str | None = None,
         src: str = "data/context/*.parquet") -> pd.DataFrame:
    """Vzorek nákupů s rysy kontextu; `where` (SQL nad x.*) nahradí vzorkování (pro test shody s poradcem)."""
    heroes = pd.read_csv(ROOT / "data/tags/heroes.csv")
    hmax = int(heroes.hero_id.max())

    def arr(col: str) -> str:
        v = dict(zip(heroes.hero_id, heroes[col]))
        return "[" + ", ".join(str(float(v.get(i, 0))) for i in range(hmax + 1)) + "]"

    def en_sum(col: str) -> str:
        return f"list_sum(list_transform(x.enemy_heroes, lambda h: {arr(col)}[h + 1]))"

    en_sp = "(x.en_sp_weapon + x.en_sp_spirit + x.en_sp_vitality)"
    my_sp = "(x.my_sp_weapon + x.my_sp_spirit + x.my_sp_vitality)"
    con.execute(f"""
    CREATE OR REPLACE TABLE s AS
    SELECT row_number() OVER () - 1 AS pid, x.match_id, x.hero_id, x.item_id, w.tier, w.fold,
           w.won - w.pre_wp AS r, w.pre_wp, x.t, x.owned_items,
           (x.al_nw - x.en_nw) / nullif(x.al_nw + x.en_nw, 0) AS nw_lead,
           x.my_nw_share, x.my_vs_top_nw, x.my_k, x.my_d, x.my_a, x.my_lvl,
           x.my_sp_weapon / nullif({my_sp}, 0) my_weapon_share, x.my_sp_spirit / nullif({my_sp}, 0) my_spirit_share,
           x.n_owned, x.top_nw_share, x.top_k, x.top_dmg_share,
           x.en_weapon_share, x.en_spirit_share, x.en_vitality_share, x.al_weapon_share, x.al_spirit_share,
           {en_sum('heal')} en_heal, {en_sum('hard_cc')} en_hard_cc, {en_sum('soft_cc')} en_soft_cc,
           {en_sum('spirit_share')} / 6 en_hero_spirit,
           {arr('spirit_share')}[x.top_nw_hero + 1] top_nw_spirit, {arr('heal')}[x.top_nw_hero + 1] top_nw_heal,
           {arr('hard_cc')}[x.top_nw_hero + 1] top_nw_cc, {arr('spirit_share')}[x.hero_id + 1] my_hero_spirit,
           {", ".join(f"x.en_tg_{t} / nullif({en_sp}, 0) en_tg_{t}_share" for t in EN_TAGS)}
    FROM '{src}' x
    JOIN 'data/purchase_wp/*.parquet' w USING (match_id, hero_id, item_id, t)
    WHERE {where or f"hash(x.match_id::VARCHAR || 'ctx') % 100 < {pct}"}   -- vzorek nezávislý na foldech (hash % 5)
    """)
    return con.execute(f"SELECT * EXCLUDE (owned_items) FROM s ORDER BY pid").df()


def item_table() -> pd.DataFrame:
    tags = pd.read_csv(ROOT / "data/tags/items.csv")
    tags["code"] = np.arange(len(tags))
    return tags.set_index("item_id")


def features(ctx: np.ndarray, hero_code: np.ndarray, item_ids: np.ndarray, items: pd.DataFrame) -> np.ndarray:
    it = items.loc[item_ids]
    return np.column_stack([it["code"].to_numpy(), hero_code, it["tier"].to_numpy(), it["cost"].to_numpy(),
                            it[list(ITEM_TAGS)].to_numpy(), ctx]).astype(np.float32)


def fit_model(X: np.ndarray, y: np.ndarray, match: np.ndarray) -> HistGradientBoostingRegressor:
    """Early stopping na odložených ZÁPASECH: nákupy jednoho zápasu sdílejí výsledek, takže validace
    na náhodných řádcích by přeučení na konkrétní zápasy neodhalila. Listy musí pokrýt stovky zápasů."""
    val = (pd.util.hash_array(match.astype(np.uint64)) % 10) == 0
    m = HistGradientBoostingRegressor(
        max_iter=500, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=max(2000, len(y) // 300),
        l2_regularization=10.0, categorical_features=[0, 1], early_stopping=True, n_iter_no_change=25,
        scoring="loss", random_state=SEED)
    return m.fit(X[~val], y[~val], X_val=X[val], y_val=y[val])


def shrunk_means(df: pd.DataFrame, keys: list[str], prior: pd.Series | float, k: float) -> pd.Series:
    """EB shrinkage průměru r ke `prior` s váhou k pseudo-pozorování."""
    g = df.groupby(keys).r.agg(["sum", "count"])
    if isinstance(prior, pd.Series):
        p = prior.reindex(g.index.get_level_values(prior.index.name)).to_numpy()
    else:
        p = prior
    return (g["sum"] + k * p) / (g["count"] + k)


def strata(df: pd.DataFrame) -> pd.Series:
    return (df.hero_id.astype(str) + "_" + df.tier.astype(str) + "_" + (df.t // 300).astype(str) + "_"
            + np.minimum((df.pre_wp * 10).astype(int), 9).astype(str))


def permute_within(df: pd.DataFrame, cols: list[str], rng: np.random.Generator) -> pd.DataFrame:
    """Placebo: zamíchá kontext (bloky sloupců společně) mezi řádky stejného strata."""
    out = df.copy()
    st = strata(df).to_numpy()
    order = np.argsort(st, kind="stable")
    st_sorted = st[order]
    bounds = np.flatnonzero(np.r_[True, st_sorted[1:] != st_sorted[:-1], True])
    perm = order.copy()
    for a, b in zip(bounds[:-1], bounds[1:]):
        perm[a:b] = order[a:b][rng.permutation(b - a)]
    out[cols] = df[cols].to_numpy()[perm]
    return out


def boot_diff(d: np.ndarray, flag: np.ndarray, match: np.ndarray, rng: np.random.Generator) -> tuple[float, float]:
    """mean(d | flag) − mean(d | ~flag), SE bootstrapem přes zápasy."""
    codes, m = np.unique(match, return_inverse=True)
    s1 = np.bincount(m, d * flag, len(codes)); n1 = np.bincount(m, flag, len(codes))
    s0 = np.bincount(m, d * ~flag, len(codes)); n0 = np.bincount(m, ~flag, len(codes))
    est = s1.sum() / n1.sum() - s0.sum() / n0.sum()
    bs = []
    for _ in range(N_BOOT):
        w = rng.poisson(1.0, len(codes))
        bs.append((w @ s1) / (w @ n1) - (w @ s0) / (w @ n0))
    return est, float(np.std(bs, ddof=1))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample-pct", type=int, default=25)
    ap.add_argument("--test-per-fold", type=int, default=150_000)
    args = ap.parse_args()
    rng = np.random.default_rng(SEED)

    con = duckdb.connect()
    con.execute("SET threads=8; SET memory_limit='6GB'; SET temp_directory='data/duckdb_tmp'")
    log("načítám vzorek")
    df = load(con, args.sample_pct)
    items = item_table()
    df = df[df.item_id.isin(items.index)].reset_index(drop=True)
    hero_codes = {h: i for i, h in enumerate(sorted(df.hero_id.unique()))}
    df["hero_code"] = df.hero_id.map(hero_codes)
    df[CTX] = df[CTX].astype(np.float32)
    log(f"{len(df):,} nákupů z {df.match_id.nunique():,} zápasů")

    all_tests = []
    cal_rows = []
    for k in sorted(df.fold.unique()):
        tr = df[df.fold != k]
        te_all = df[df.fold == k]
        te = te_all.sample(min(args.test_per_fold, len(te_all)), random_state=SEED + int(k))
        X = features(tr[CTX].to_numpy(), tr.hero_code.to_numpy(), tr.item_id.to_numpy(), items)
        log(f"fold {k}: trénink kontextového modelu na {len(tr):,} nákupech")
        m_ctx = fit_model(X, tr.r.to_numpy(), tr.match_id.to_numpy())
        log(f"fold {k}: placebo model (kontext zamíchaný uvnitř strat)")
        trp = permute_within(tr, CTX[2:], rng)   # t a pre_wp jsou součástí strata, míchá se zbytek
        Xp = features(trp[CTX].to_numpy(), trp.hero_code.to_numpy(), trp.item_id.to_numpy(), items)
        m_pl = fit_model(Xp, tr.r.to_numpy(), tr.match_id.to_numpy())
        del X, Xp, trp

        # baseline z trénovacích foldů
        g_item = shrunk_means(tr, ["item_id"], 0.0, 2000)
        g_item.index.name = "item_id"
        g_hero = shrunk_means(tr, ["hero_id", "item_id"], g_item, 500)
        pop = tr.assign(tb=tr.t // 300).groupby(["hero_id", "tb", "item_id"]).size()

        # kandidáti: stejný tier, ještě nevlastněný (+ koupený předmět)
        con.register("te_ids", te[["pid"]])
        cand = con.execute(f"""
          SELECT s.pid, i.item_id
          FROM s SEMI JOIN te_ids USING (pid)
          JOIN read_csv('{(ROOT / 'data/tags/items.csv').as_posix()}') i ON i.tier = s.tier
          WHERE i.item_id = s.item_id OR NOT list_contains(s.owned_items, i.item_id)
        """).df()
        cand = cand[cand.item_id.isin(items.index)]
        te_idx = te.set_index("pid")
        ctx_c = te_idx.loc[cand.pid, CTX].to_numpy()
        hc = te_idx.loc[cand.pid, "hero_code"].to_numpy()
        Xc = features(ctx_c, hc, cand.item_id.to_numpy(), items)
        cand["ctx"] = m_ctx.predict(Xc)
        cand["placebo"] = m_pl.predict(Xc)
        del Xc, ctx_c
        cand["global"] = g_item.reindex(cand.item_id).fillna(0).to_numpy()
        hero_ids = te_idx.loc[cand.pid, "hero_id"].to_numpy()
        hk = pd.MultiIndex.from_arrays([hero_ids, cand.item_id.to_numpy()])
        cand["hero"] = pd.Series(g_hero.reindex(hk).to_numpy()).fillna(pd.Series(cand["global"].to_numpy())).to_numpy()
        tb = (te_idx.loc[cand.pid, "t"].to_numpy() // 300)
        pk = pd.MultiIndex.from_arrays([hero_ids, tb, cand.item_id.to_numpy()])
        cand["popular"] = pop.reindex(pk).fillna(0).to_numpy() + rng.random(len(cand)) * 1e-3
        cand["random"] = rng.random(len(cand))
        # kombinace pro živého poradce: váhy z regrese relativních predikcí (fáze 3, reports/context_relative.csv)
        cand["combo"] = COMBO_W["hero"] * cand["hero"] + COMBO_W["ctx"] * cand["ctx"]
        cand["bought"] = (cand.item_id.to_numpy() == te_idx.loc[cand.pid, "item_id"].to_numpy())

        res = te[["pid", "match_id", "hero_id", "tier", "t", "pre_wp", "r"]].copy().set_index("pid")
        res["n_cand"] = cand.groupby("pid").size()
        for meth in ("ctx", "placebo", "global", "hero", "popular", "random", "combo"):
            rank = cand.groupby("pid")[meth].rank(ascending=False, method="first")
            res[f"rank_{meth}"] = rank[cand.bought.to_numpy()].groupby(cand.pid[cand.bought]).min()
            if meth in ("ctx", "placebo", "hero", "global"):
                res[f"pred_{meth}"] = cand.loc[cand.bought, ["pid", meth]].groupby("pid")[meth].first()
                res[f"mean_{meth}"] = cand.groupby("pid")[meth].mean()
        res["fold"] = k
        all_tests.append(res.reset_index())
        log(f"fold {k}: {len(res):,} testovacích nákupů, průměrně {res.n_cand.mean():.1f} kandidátů; "
            f"iterací ctx {m_ctx.n_iter_}, placebo {m_pl.n_iter_}")

    te = pd.concat(all_tests, ignore_index=True).dropna(subset=["rank_ctx"])
    te["d"] = te.r - te.groupby(strata(te)).r.transform("mean")

    rows = []
    for meth in ("ctx", "placebo", "global", "hero", "popular", "random", "combo"):
        flag = (te[f"rank_{meth}"] <= TOP_K).to_numpy()
        est, se = boot_diff(te.d.to_numpy(), flag, te.match_id.to_numpy(), rng)
        rows.append({"metoda": meth, "podil_top3": flag.mean(), "rozdil_r_pb": 100 * est, "se_pb": 100 * se,
                     "z": est / se})
    # přímé srovnání kontext vs. hrdinové: rozdíl rozdílů na stejných nákupech
    for new, base in (("ctx", "hero"), ("ctx", "placebo"), ("combo", "hero"), ("combo", "global")):
        f1 = (te[f"rank_{new}"] <= TOP_K).to_numpy(); f0 = (te[f"rank_{base}"] <= TOP_K).to_numpy()
        codes, mm = np.unique(te.match_id.to_numpy(), return_inverse=True)
        d = te.d.to_numpy()

        def stat(w: np.ndarray) -> float:
            def diff(f: np.ndarray) -> float:
                s1 = np.bincount(mm, d * f, len(codes)); n1 = np.bincount(mm, f, len(codes))
                s0 = np.bincount(mm, d * ~f, len(codes)); n0 = np.bincount(mm, ~f, len(codes))
                return (w @ s1) / (w @ n1) - (w @ s0) / (w @ n0)
            return diff(f1) - diff(f0)
        est = stat(np.ones(len(codes)))
        se = float(np.std([stat(rng.poisson(1.0, len(codes))) for _ in range(N_BOOT)], ddof=1))
        rows.append({"metoda": f"{new} − {base}", "podil_top3": np.nan, "rozdil_r_pb": 100 * est, "se_pb": 100 * se,
                     "z": est / se})
    bt = pd.DataFrame(rows)
    bt.to_csv(ROOT / "reports/context_backtest.csv", index=False)
    log("backtest top-3 (rozdíl rezidua nákupů v top 3 vs. ostatních ve stejném stratu):\n"
        + bt.to_string(index=False, float_format=lambda v: f"{v:.3f}"))

    # kalibrace: predikce pro koupený předmět v decilech
    for meth in ("ctx", "placebo", "hero"):
        q = pd.qcut(te[f"pred_{meth}"], 10, labels=False, duplicates="drop")
        g = te.groupby(q).agg(pred=(f"pred_{meth}", "mean"), real=("r", "mean"), n=("r", "size"))
        for i, row in g.iterrows():
            cal_rows.append({"metoda": meth, "decil": i, "pred_pb": 100 * row.pred, "real_pb": 100 * row.real,
                             "n": int(row.n)})
    # přírůstek kontextu nad WPA po hrdinech
    te["inc_pred"] = te.pred_ctx - te.pred_hero
    te["inc_real"] = te.r - te.pred_hero
    q = pd.qcut(te.inc_pred, 10, labels=False, duplicates="drop")
    g = te.groupby(q).agg(pred=("inc_pred", "mean"), real=("inc_real", "mean"), n=("r", "size"))
    for i, row in g.iterrows():
        cal_rows.append({"metoda": "ctx − hero (přírůstek)", "decil": i, "pred_pb": 100 * row.pred,
                         "real_pb": 100 * row.real, "n": int(row.n)})
    x, y = te.inc_pred.to_numpy(), te.inc_real.to_numpy()
    slope = np.cov(x, y)[0, 1] / np.var(x, ddof=1)

    # Relativní predikce (předmět − průměr kandidátů ve stejné situaci): jen tahle část rozhoduje o
    # doporučení. Část kontextu společná všem předmětům (např. K/D hráče předpovídá výhru) se odečte.
    # Y = r − průměr ctx přes kandidáty; regrese na relativní ctx a relativní hero / placebo, SE bootstrapem.
    for meth in ("ctx", "placebo", "hero", "global"):
        te[f"rel_{meth}"] = te[f"pred_{meth}"] - te[f"mean_{meth}"]
    te["y_rel"] = te.r - te.mean_ctx
    codes, mm = np.unique(te.match_id.to_numpy(), return_inverse=True)
    rel_rows = []
    for name, cols in (("ctx", ["rel_ctx"]), ("hero", ["rel_hero"]), ("placebo", ["rel_placebo"]),
                       ("ctx + hero", ["rel_ctx", "rel_hero"]), ("ctx + placebo", ["rel_ctx", "rel_placebo"])):
        Xr = np.column_stack([np.ones(len(te))] + [te[c].to_numpy() for c in cols])
        yr = te.y_rel.to_numpy()

        def coef(w: np.ndarray) -> np.ndarray:
            ww = w[mm]
            return np.linalg.lstsq(Xr * np.sqrt(ww)[:, None], yr * np.sqrt(ww), rcond=None)[0]
        est = coef(np.ones(len(codes)))
        bs = np.array([coef(rng.poisson(1.0, len(codes)).astype(float)) for _ in range(100)])
        for j, c in enumerate(cols):
            rel_rows.append({"model": name, "promenna": c, "koef": est[j + 1], "se": bs[:, j + 1].std(ddof=1),
                             "z": est[j + 1] / bs[:, j + 1].std(ddof=1)})
    rel = pd.DataFrame(rel_rows)
    rel.to_csv(ROOT / "reports/context_relative.csv", index=False)
    log("relativní predikce (koef. 1 = predikce rozdílu mezi předměty sedí, 0 = žádný signál):\n"
        + rel.to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    te.to_parquet(ROOT / "data/models/context_backtest_test.parquet")
    cal = pd.DataFrame(cal_rows)
    cal.to_csv(ROOT / "reports/context_calibration.csv", index=False)
    log(f"sklon přírůstku kontextu (r − hero vs. ctx − hero): {slope:.2f} (1 = dokonalá kalibrace, 0 = žádný signál)")
    log("kalibrace:\n" + cal.to_string(index=False, float_format=lambda v: f"{v:.2f}"))

    # finální model na celém vzorku pro živého poradce
    log("finální model na celém vzorku")
    X = features(df[CTX].to_numpy(), df.hero_code.to_numpy(), df.item_id.to_numpy(), items)
    final = fit_model(X, df.r.to_numpy(), df.match_id.to_numpy())
    out = ROOT / "data/models"
    out.mkdir(parents=True, exist_ok=True)
    joblib.dump({"model": final, "ctx": CTX, "item_tags": ITEM_TAGS, "hero_codes": hero_codes,
                 "items": items.reset_index()}, out / "context_hgb.joblib")
    (ROOT / "reports/context_model_meta.json").write_text(json.dumps({
        "n_purchases": int(len(df)), "n_matches": int(df.match_id.nunique()), "sample_pct": args.sample_pct,
        "n_test": int(len(te)), "incremental_slope": float(slope), "n_iter_final": int(final.n_iter_)},
        indent=1), encoding="utf-8")
    log("hotovo")


if __name__ == "__main__":
    main()
