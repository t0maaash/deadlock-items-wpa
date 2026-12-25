"""Kontrola 2 fáze B: mají nákupy, které rozbor označí za dobré, lepší výsledek než ty označené za slabé?

Test mimo čas: bere jen zápasy, na kterých se kontextový model netrénoval, a WPA předmětů ze starší verze v gitu
(--wpa-rev, spočítaná ze stejných starých zápasů jako model). Skóre = stejný vzorec jako src/advisor.py.
Výsledek nákupu = reziduum r (výhra − šance před nákupem) proti průměru stejného strata
(hrdina × tier × 5 min × šance na výhru). SE bootstrapem po zápasech.

    python scripts/postgame_check.py [--matches 12000]

Výstup: reports/postgame_check.csv, data/models/postgame_quality.json (rozložení průměrné ztráty na nákup
u hráčů, aby šel jeden zápas s něčím srovnat).
"""
from __future__ import annotations

import argparse
import io
import json
import pathlib
import subprocess
import sys
import time

import duckdb
import joblib
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import advisor  # noqa: E402
import build_context  # noqa: E402
import context_model as cm  # noqa: E402

DIR = ROOT / "data/postgame/check"
GAPS = [-0.001, 0.5, 1, 1.5, 2, 3, 4, 99]


def log(m: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)


def git_csv(rev: str, path: str) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(subprocess.run(["git", "show", f"{rev}:{path}"], cwd=ROOT, check=True,
                                                 capture_output=True).stdout))


def old_assets(rev: str) -> advisor.Assets:
    """Poradce s WPA ze starší verze v gitu, aby se netestovalo na zápasech, ze kterých WPA vzniklo."""
    a = advisor.load_assets()
    ids = {n: i for i, n in a.items.name.items()}
    a.hero_wpa = {(int(r.hero_id), ids[r.name]): r.wpa_shrunk / 100
                  for r in git_csv(rev, "reports/hero_wpa.csv").itertuples() if r.name in ids}
    a.global_wpa = {ids[r.name]: r.wpa / 100 - advisor.RARE_WPA
                    for r in git_csv(rev, "reports/wpa_items_hero_adjusted.csv").itertuples() if r.name in ids}
    a.mu.team = oos_team()
    return a


def sample_context(n: int, batch: int = 1000) -> str:
    """Vzorek zápasů, které nejsou v trénovacím kontextu, a jejich rysy. Po dávkách, aby stačilo pár GB paměti."""
    DIR.mkdir(parents=True, exist_ok=True)
    raw = DIR / f"raw_{n}.parquet"
    if not raw.exists():
        con = duckdb.connect()
        con.execute("SET threads=3; SET memory_limit='1500MB'; SET temp_directory='data/duckdb_tmp'")
        con.execute(f"""COPY (SELECT * FROM 'data/raw/*.parquet' WHERE match_id IN (
          SELECT match_id FROM (SELECT DISTINCT match_id FROM 'data/raw/*.parquet')
          WHERE match_id NOT IN (SELECT match_id FROM 'data/context/*.parquet')
          ORDER BY hash(match_id) LIMIT {n})) TO '{raw.as_posix()}'""")
        con.close()
    for k in range(parts := max(1, n // batch)):
        ctx, part = DIR / f"ctx_{n}_{k:02d}.parquet", DIR / "part.parquet"
        if not ctx.exists():
            duckdb.sql(f"COPY (SELECT * FROM '{raw.as_posix()}' WHERE match_id % {parts} = {k}) TO '{part.as_posix()}'")
            n_m, n_q = build_context.build_chunk(part.as_posix(), ctx, "1500MB", 3)
            log(f"kontext {k + 1}/{parts}: {n_m} zápasů, {n_q:,} nákupů")
    return (DIR / f"ctx_{n}_*.parquet").as_posix()


def team_matrix(items: pd.DataFrame, team: dict[tuple[int, int], float]) -> np.ndarray:
    """Vliv nepřátel jako matice nepřítel × předmět (pořadí předmětů podle `items`)."""
    pos = {i: k for k, i in enumerate(items.index)}
    out = np.zeros((256, len(pos)), np.float32)
    for (i, e), b in team.items():
        if i in pos:
            out[e, pos[i]] = b
    return out


def oos_team() -> dict[tuple[int, int], float]:
    """Vliv nepřátel jen ze zápasů, na kterých se učil kontextový model; testovací zápasy v nich nejsou."""
    f = DIR / "team_oos.parquet"
    newest = max(p.stat().st_mtime for p in (ROOT / "data/context").glob("*.parquet"))
    if not f.exists() or f.stat().st_mtime < newest:
        import build_matchups as bm
        con = bm.connect()
        DIR.mkdir(parents=True, exist_ok=True)
        bm.effects(con, "match_id IN (SELECT match_id FROM 'data/context/*.parquet')")[0].to_parquet(f)
        con.close()
        log("vlivy nepřátel bez testovacích zápasů spočítané")
    d = pd.read_parquet(f)
    return dict(zip(zip(d.item_id.astype(int), d.enemy_id.astype(int)), d.b.astype(float)))


def score(con: duckdb.DuckDBPyConnection, te: pd.DataFrame, a: advisor.Assets, chunk: int = 20_000,
          parts: bool = False) -> pd.DataFrame:
    """Skóre jako naživo (bez linky a vlastní zkušenosti). `parts`: i sloupce c_* = složky proti průměru tieru."""
    items = a.items   # kódy předmětů musí být ty, se kterými se učil model
    con.register("shop", items.reset_index()[["item_id", "tier"]])
    order = list(items.index)
    pos = {i: k for k, i in enumerate(order)}
    hmax = 256
    team = team_matrix(items, a.mu.team)
    lift = np.zeros((hmax, hmax, len(order)), np.float32)
    pro = a.pro.reset_index()
    pro = pro[pro.item_id.isin(pos)]
    lift[pro.hero_id, pro.enemy_id, pro.item_id.map(pos)] = np.clip(np.log(pro.lift), -1, 1)
    con.execute("CREATE OR REPLACE TABLE parts (item_id UINTEGER, part UINTEGER)")
    con.executemany("INSERT INTO parts VALUES (?, ?)", [(i, c) for i, cs in a.parts.items() for c in cs])
    out = []
    te = te.set_index("pid")
    for lo in range(0, len(te), chunk):
        part = te.iloc[lo:lo + chunk]
        con.register("te_ids", part.reset_index()[["pid"]])
        cand = con.execute("""
          SELECT s.pid, i.item_id FROM s SEMI JOIN te_ids USING (pid)
          JOIN shop i ON i.tier = s.tier
          WHERE i.item_id = s.item_id OR (NOT list_contains(s.owned_items, i.item_id) AND NOT EXISTS (
            SELECT 1 FROM parts p WHERE p.part = i.item_id AND list_contains(s.owned_items, p.item_id)))""").df()
        con.unregister("te_ids")
        rows = part.loc[cand.pid]
        ids = cand.item_id.to_numpy()
        hero = rows.hero_id.to_numpy().astype(int)
        X = cm.features(rows[cm.CTX].to_numpy(np.float32), rows.hero_id.map(a.hero_codes).to_numpy(float), ids, items)
        ctx = a.model.predict(X)
        hw = np.array([a.hero_wpa.get(k, a.global_wpa.get(k[1], 0.0)) for k in zip(hero, ids.tolist())])
        en = np.stack(rows.enemy_heroes.to_numpy()).astype(int)
        p = lift[hero[:, None], en, pd.Series(ids).map(pos).to_numpy()[:, None]].sum(1)
        e = team[en, pd.Series(ids).map(pos).to_numpy()[:, None]].sum(1)
        cand["combo"] = 100 * (advisor.COMBO_W["hero"] * hw + advisor.COMBO_W["ctx"] * ctx + advisor.COMBO_W["team"] * e
                               + advisor.PRO_W * p)
        cand["base"] = 100 * (advisor.COMBO_W["hero"] * hw + advisor.COMBO_W["ctx"] * ctx)
        cand["ctx"] = 100 * ctx
        cand["bought"] = ids == rows.item_id.to_numpy()
        g = cand.groupby("pid")
        cand["rank"] = g.combo.rank(ascending=False, method="first")
        cand["gap"] = g.combo.transform("max") - cand.combo
        cand["rel"] = cand.combo - g.combo.transform("mean")
        cand["rank_base"] = g.base.rank(ascending=False, method="first")
        cand["rel_ctx"] = cand.ctx - g.ctx.transform("mean")
        cand["n_cand"] = g.combo.transform("size")
        cols = ["rank", "rank_base", "gap", "rel", "rel_ctx", "n_cand"]
        if parts:
            for name, v in (("hero", hw), ("ctx", ctx), ("pro", advisor.PRO_LIFT * p), ("team", e)):
                cand[f"c_{name}"] = v
                cand[f"c_{name}"] -= cand.groupby("pid")[f"c_{name}"].transform("mean")
                cols.append(f"c_{name}")
        out.append(cand[cand.bought].set_index("pid")[cols])
        log(f"{min(lo + chunk, len(te)):,}/{len(te):,}")
    return te.join(pd.concat(out))


def boot(d: pd.DataFrame, f, rng, n: int = 200) -> tuple[float, float]:
    """Odhad a SE: f(váhy řádků) → číslo, váhy se losují po zápasech."""
    _, mm = np.unique(d.match_id.to_numpy(), return_inverse=True)
    k = mm.max() + 1
    return f(np.ones(len(d))), float(np.std([f(rng.poisson(1.0, k)[mm]) for _ in range(n)], ddof=1))


def quality(f: pd.DataFrame, slope: float, slope_se: float) -> dict:
    """Rozložení průměrné ztráty na nákup po hráčích; f = výstup score() pro celé zápasy s account_id."""
    pm = f.groupby(["match_id", "account_id"]).agg(gap=("gap", "mean"), top3=("rank", lambda r: (r <= 3).mean()),
                                                   n=("gap", "size"), hero_id=("hero_id", "first"))
    pm = pm[pm.n >= 8]
    qs = [round(q, 2) for q in np.arange(0.05, 1, 0.05)]
    log(f"rozložení z {len(pm):,} hráčů: medián ztráty {pm.gap.median():.2f} pb na nákup, top 3 u {pm.top3.median():.0%}")
    return {"n": len(pm), "q": qs, "gap": pm.gap.quantile(qs).round(3).tolist(),
            "top3": pm.top3.quantile(qs).round(3).tolist(), "slope": slope, "slope_se": slope_se,
            "hero_gap": {int(h): g.gap.quantile(qs).round(3).tolist() for h, g in pm.groupby("hero_id") if len(g) >= 150}}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--matches", type=int, default=12000)
    ap.add_argument("--per-match", type=float, default=0.10, help="podíl nákupů z každého zápasu")
    ap.add_argument("--wpa-rev", default="db6fef5", help="verze WPA spočítaná ze zápasů, na kterých se učil model")
    args = ap.parse_args()
    rng = np.random.default_rng(0)
    a = old_assets(args.wpa_rev)
    ctx = sample_context(args.matches)
    con = duckdb.connect()
    con.execute("SET threads=3; SET memory_limit='1500MB'; SET temp_directory='data/duckdb_tmp'")
    # celé zápasy (1 z 12) kvůli rozložení po hráčích, z ostatních jen část nákupů
    pick = (f"(x.match_id % 12 = 0 OR hash(x.match_id::VARCHAR || x.item_id || '-' || x.t || '-' || x.hero_id) % 1000 "
            f"< {round(1000 * args.per_match)})")
    df = cm.load(con, 0, where=pick, src=ctx)
    extra = con.execute(f"SELECT match_id, hero_id, item_id, t, any_value(account_id) account_id, "
                        f"any_value(enemy_heroes) enemy_heroes FROM '{ctx}' x WHERE {pick} GROUP BY 1, 2, 3, 4").df()
    df = df.merge(extra, on=["match_id", "hero_id", "item_id", "t"])
    te = df[df.item_id.isin(a.items.index) & df.hero_id.isin(a.hero_codes)].copy()
    log(f"{len(te):,} nákupů z {te.match_id.nunique():,} nových zápasů")
    te = score(con, te, a)
    te["d"] = 100 * (te.r - te.groupby(cm.strata(te)).r.transform("mean"))

    rows = []

    def compare(name: str, good: np.ndarray, bad: np.ndarray, d: pd.DataFrame = te) -> None:
        x = d.d.to_numpy()
        est, se = boot(d, lambda w: np.average(x[good], weights=w[good]) - np.average(x[bad], weights=w[bad]), rng)
        rows.append({"srovnani": name, "n_dobre": int(good.sum()), "n_slabe": int(bad.sum()), "rozdil_pb": est,
                     "se_pb": se, "z": est / se})
    compare("top 3 vs. ostatní", (te["rank"] <= 3).to_numpy(), (te["rank"] > 3).to_numpy())
    compare("top 3 vs. ostatní, bez soupeřů a top hráčů", (te.rank_base <= 3).to_numpy(), (te.rank_base > 3).to_numpy())
    for thr in (2, 3):
        compare(f"ztráta < 1 pb vs. ≥ {thr} pb", (te.gap < 1).to_numpy(), (te.gap >= thr).to_numpy())
    for lo, hi, nm in ((0, 600, "do 10. min"), (600, 1200, "10.–20. min"), (1200, 9e9, "po 20. min")):
        s = te[(te.t >= lo) & (te.t < hi)]
        compare(f"top 3 vs. ostatní, {nm}", (s["rank"] <= 3).to_numpy(), (s["rank"] > 3).to_numpy(), s)
    x, y = te.gap.to_numpy(), te.d.to_numpy()
    est, se = boot(te, lambda w: -np.cov(x, y, aweights=w + 1e-12)[0, 1] / np.cov(x, aweights=w + 1e-12), rng)
    rows.append({"srovnani": "skutečná ztráta na 1 pb předpovězené ztráty", "n_dobre": len(te), "n_slabe": 0,
                 "rozdil_pb": est, "se_pb": se, "z": est / se})
    res = pd.DataFrame(rows)
    res.to_csv(ROOT / "reports/postgame_check.csv", index=False)
    print(res.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
    b = te.groupby(pd.cut(te.gap, GAPS), observed=True).agg(n=("d", "size"), ztrata=("gap", "mean"), d=("d", "mean"))
    print(b.to_string(float_format=lambda v: f"{v:.2f}"))

    # rozložení po hráčích se současnými WPA, stejně jako rozbor vlastních zápasů
    f = score(con, te.loc[te.match_id % 12 == 0, [c for c in df.columns if c != "pid"]].reset_index(), advisor.load_assets())
    (ROOT / "data/models/postgame_quality.json").write_text(json.dumps(quality(f, est, se), indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
