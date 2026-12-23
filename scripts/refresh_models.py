"""Obnova živého poradce po patchi: tabulka předmětů a hrdinů, kontextový model, šance na výhru.

Volá ji denní aktualizace (update_pipeline.py) po přepočtu WPA. Běží, jen když je potřeba: jiné okno dat (patch) nebo
jiná sada kupovaných předmětů. Víc zápasů ze stejného patche důvod není, vzorek k učení je stejně velký a zkouška 23. 12. 2026
zlepšení neukázala. Vše se počítá stranou v data/refresh a poradci se
předá najednou, až když nové modely projdou kontrolou na zápasech, na kterých se neučily:

1. kontextový model má vlastní signál: sklon skutečného výsledku na předpověď (předmět proti ostatním v tieru) je
   kladný aspoň o 2 SE,
2. pořadí předmětů s ním není průkazně horší než se současným (rozdíl top 3 vs. ostatní, −2 SE),
3. šance na výhru nemá log loss horší o víc než 0,002.

Když neprojde, zůstanou předchozí modely a zkusí se to znovu, až přibude aspoň 20 % zápasů. Výsledek každého pokusu je
v reports/model_refresh.csv. Předchozí verze zůstává v data/models/previous.

    python scripts/refresh_models.py [--force] [--dry-run]   # dry-run: spočítat a zkontrolovat, ale nepředat
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import io
import json
import math
import os
import pathlib
import shutil
import sys
import time

import duckdb
import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import log_loss

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import advisor  # noqa: E402
import advisor_service  # noqa: E402
import build_context  # noqa: E402
import build_hero_tags  # noqa: E402
import build_item_tags  # noqa: E402
import build_live_models  # noqa: E402
import context_model as cm  # noqa: E402
import postgame_check as pc  # noqa: E402
from postgame_check import log  # noqa: E402

S = ROOT / "data/refresh"
META = ROOT / "data/models/refresh.json"
TRAIN_MATCHES, TEST_MATCHES, BATCH = 32_000, 12_000, 1_000
FILES = ("data/tags/items.csv", "data/tags/heroes.csv", "data/models/live_wp.joblib", "data/models/ctx_reference.json",
         "data/models/postgame_quality.json", "data/models/context_hgb.joblib")
IS_TEST = f"hash(x.match_id::VARCHAR || 'refresh') % 1000 < {round(1000 * TEST_MATCHES / (TRAIN_MATCHES + TEST_MATCHES))}"


def reason(meta: dict, window: int, n: int, same_items: bool) -> str | None:
    """Proč modely obnovit; None = není potřeba."""
    last = meta.get("rejected")
    if last and last["window"] == window and n < 1.2 * last["matches"]:
        return None
    if meta.get("window") != window:
        return "nový patch" if meta else "první obnova"
    if not same_items:
        return "jiná sada předmětů"
    return None


def tags() -> bool:
    """Nové tabulky do S. Vrací, jestli jsou předměty (tier 1–4) stejné jako teď."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        build_item_tags.main()
        build_hero_tags.main()
    print("\n".join(out.getvalue().splitlines()[:2]), flush=True)
    keys = ["item_id", "tier", "cost", "slot"]
    old, new = (pd.read_csv(b / FILES[0]).query("tier <= 4") for b in (ROOT, S))
    a, b = (set(map(tuple, d[keys].to_numpy().tolist())) for d in (old, new))
    names = pd.concat([old, new]).drop_duplicates("item_id").set_index("item_id").name
    for label, d in (("přibylo / změněno", b - a), ("zmizelo / změněno", a - b)):
        if d:
            log(f"předměty, {label}: {', '.join(names[x[0]] for x in sorted(d))}")
    return a == b


WAIT = {"left": 3600.0}   # kolik celkem čekat na konec hry


def wait_for_game() -> None:
    """Při hře nepočítat; po hodině čekání to nechat na příští spuštění."""
    while advisor_service.game_running():
        if WAIT["left"] <= 0:
            sys.exit("Deadlock pořád běží, obnovu modelů odkládám na příště")
        time.sleep(30)
        WAIT["left"] -= 30


def make_context(n: int) -> str:
    """Rysy nákupů pro náhodný vzorek zápasů (stejný hash jako context_model.load), po dávkách kvůli paměti."""
    pct = min(100, math.ceil(100 * (TRAIN_MATCHES + TEST_MATCHES) / n))
    parts = max(1, round(n * pct / 100 / BATCH))
    build_context.OUT = S / "context"
    build_context.OUT.mkdir(parents=True)
    con = pc.duckdb.connect()
    part = S / "part.parquet"
    (S / "raw").mkdir()
    for f in sorted((ROOT / "data/raw").glob("*.parquet")):   # vzorek vytáhnout jednou, dávky pak čtou jen jeho
        con = connect()
        con.execute(f"""COPY (SELECT * FROM '{f.as_posix()}' WHERE hash(match_id::VARCHAR || 'ctx') % 100 < {pct})
                        TO '{(S / 'raw' / f.name).as_posix()}'""")
        con.close()
    log(f"vzorek {pct} % zápasů, {parts} dávek")
    for k in range(parts):
        wait_for_game()
        con = connect()
        con.execute(f"""COPY (SELECT * FROM '{(S / 'raw').as_posix()}/*.parquet'
                        WHERE hash(match_id) % {parts} = {k}) TO '{part.as_posix()}'""")
        con.close()
        n_m, n_q = build_context.build_chunk(part.as_posix(), S / f"context/{k:03d}.parquet", "2GB", 4)
        if k % 10 == 0 or k == parts - 1:
            log(f"kontext {k + 1}/{parts}: {n_m} zápasů, {n_q:,} nákupů")
    return (S / "context/*.parquet").as_posix()


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("SET threads=4; SET memory_limit='2GB'; SET temp_directory='data/duckdb_tmp'; "
                "SET preserve_insertion_order=false")
    return con


def fit_context(src: str) -> None:
    """Kontextový model z trénovacích zápasů; po částech, aby v paměti zůstala jen matice float32."""
    items = cm.item_table()
    con = connect()
    codes = {h: i for i, (h,) in enumerate(con.execute(f"SELECT DISTINCT hero_id FROM '{src}' ORDER BY 1").fetchall())}
    X, y, m = [], [], []
    for k in range(8):
        d = cm.load(con, 0, where=f"NOT ({IS_TEST}) AND x.match_id % 8 = {k}", src=src)
        d = d[d.item_id.isin(items.index)]
        X.append(cm.features(d[cm.CTX].to_numpy(np.float32), d.hero_id.map(codes).to_numpy(float), d.item_id.to_numpy(), items))
        y.append(d.r.to_numpy())
        m.append(d.match_id.to_numpy())
    con.close()
    X, y, m = np.concatenate(X), np.concatenate(y), np.concatenate(m)
    log(f"učím kontextový model: {len(y):,} nákupů z {len(np.unique(m)):,} zápasů")
    model = cm.fit_model(X, y, m)
    joblib.dump({"model": model, "ctx": cm.CTX, "item_tags": cm.ITEM_TAGS, "hero_codes": codes, "items": items.reset_index()},
                S / FILES[5])


def check(src: str) -> tuple[dict, dict]:
    """Nový a současný model na stejných testovacích zápasech. Vrací čísla a rozložení po hráčích pro rozbor."""
    new, old = advisor.load_assets(S), advisor.load_assets()
    con = connect()
    whole = "hash(x.match_id::VARCHAR || 'cele') % 12 = 0"   # celé zápasy kvůli rozložení po hráčích
    pick = f"({IS_TEST}) AND ({whole} OR hash(x.match_id::VARCHAR || x.item_id || '-' || x.t || '-' || x.hero_id) % 100 < 8)"
    te = cm.load(con, 0, where=pick, src=src)
    extra = con.execute(f"SELECT match_id, hero_id, item_id, t, any_value(account_id) account_id, any_value({whole}) whole, "
                        f"any_value(enemy_heroes) enemy_heroes FROM '{src}' x WHERE {pick} GROUP BY 1, 2, 3, 4").df()
    te = te.merge(extra, on=["match_id", "hero_id", "item_id", "t"])
    te = te[te.item_id.isin(new.items.index) & te.hero_id.isin(new.hero_codes)]
    log(f"kontrola na {len(te):,} nákupech z {te.match_id.nunique():,} zápasů")
    with contextlib.redirect_stdout(io.StringIO()):
        a = pc.score(con, te, new).reset_index()
        both = a[a.item_id.isin(old.items.index) & a.hero_id.isin(old.hero_codes)]
        o = pc.score(con, both[te.columns], old)
    a["d"] = 100 * (a.r - a.groupby(cm.strata(a)).r.transform("mean"))
    rng = np.random.default_rng(0)

    def slope(d: pd.DataFrame) -> tuple[float, float]:
        x, y = d.rel_ctx.to_numpy(), d.d.to_numpy()
        return pc.boot(d, lambda w: np.cov(x, y, aweights=w + 1e-12)[0, 1] / np.cov(x, aweights=w + 1e-12), rng)
    x = a[a.pid.isin(o.index)].set_index("pid")
    o = o.loc[x.index].assign(d=x.d)
    d, f_new, f_old = x.d.to_numpy(), (x["rank"] <= 3).to_numpy(), (o["rank"] <= 3).to_numpy()

    def top3(w: np.ndarray, f: np.ndarray) -> float:
        return np.average(d[f], weights=w[f]) - np.average(d[~f], weights=w[~f])
    s, se = slope(a)
    s_old, se_old = slope(o.reset_index())
    diff, diff_se = pc.boot(x, lambda w: top3(w, f_new) - top3(w, f_old), rng)
    one = np.ones(len(d))
    gx, gd = a.gap.to_numpy(), a.d.to_numpy()
    g, g_se = pc.boot(a, lambda w: -np.cov(gx, gd, aweights=w + 1e-12)[0, 1] / np.cov(gx, aweights=w + 1e-12), rng)
    con.close()
    return ({"n_test": len(a), "sklon": s, "sklon_se": se, "sklon_soucasny": s_old, "sklon_soucasny_se": se_old,
             "top3_pb": top3(one, f_new), "top3_soucasny_pb": top3(one, f_old), "rozdil_pb": diff, "rozdil_se": diff_se},
            pc.quality(a[a.whole], g, g_se))


def verdict(r: dict) -> list[str]:
    """Důvody, proč nové modely nepoužít (prázdné = projdou)."""
    bad = []
    if not r["sklon"] > 2 * r["sklon_se"]:
        bad.append("kontextový model nemá průkazný signál")
    if not r["rozdil_pb"] > -2 * r["rozdil_se"]:
        bad.append("pořadí předmětů je horší než současné")
    if not r["logloss"] <= r["logloss_soucasny"] + 0.002:
        bad.append("šance na výhru je méně přesná")
    return bad


def hand_over(root: pathlib.Path = ROOT, stage: pathlib.Path = S) -> None:
    """Předá nové soubory. Nejdřív záloha a kopie na stejný disk, pak jen přejmenování; při chybě se vrátí záloha."""
    prev = root / "data/models/previous"
    prev.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        if (root / f).exists():
            shutil.copy2(root / f, prev / pathlib.Path(f).name)
        shutil.copy2(stage / f, (root / f).with_suffix(".new"))
    try:
        for f in FILES:
            os.replace((root / f).with_suffix(".new"), root / f)
    except OSError:
        for f in FILES:
            if (prev / pathlib.Path(f).name).exists():
                shutil.copy2(prev / pathlib.Path(f).name, root / f)
            (root / f).with_suffix(".new").unlink(missing_ok=True)
        raise


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), 0x4000)   # BELOW_NORMAL
    t0 = time.time()
    state = json.loads((ROOT / "data/pipeline_state.json").read_text(encoding="utf-8"))
    window, n = state["window_start"], state["matches"]
    meta = json.loads(META.read_text(encoding="utf-8")) if META.exists() else {}

    shutil.rmtree(S, ignore_errors=True)
    for d in ("data/tags", "data/models"):
        (S / d).mkdir(parents=True)
    try:
        build_item_tags.OUT, build_hero_tags.OUT = S / FILES[0], S / FILES[1]
        build_context.TAGS_CSV, cm.ROOT = S / FILES[0], S
        why = reason(meta, window, n, tags())
        if not (why or args.force):
            log("modely poradce jsou aktuální")
            return
        log(f"obnova modelů: {why or 'vynucená'}")
        src = make_context(n)
        wait_for_game()
        fit_context(src)
        wp, ll, (Xt, yt) = build_live_models.fit_wp()
        joblib.dump(wp, S / FILES[2])
        cur = ROOT / FILES[2]
        ll_old = log_loss(yt, joblib.load(cur).predict_proba(Xt)[:, 1]) if cur.exists() else math.inf
        build_live_models.reference(S / FILES[3], src=src)
        r, quality = check(src)
        (S / FILES[4]).write_text(json.dumps(quality, indent=1), encoding="utf-8")
        r |= {"logloss": ll, "logloss_soucasny": ll_old}
        bad = verdict(r)
        row = {"cas": time.strftime("%Y-%m-%d %H:%M"), "patch": state["window_title"], "duvod": why or "vynucená", "zapasu": n,
               "pouzito": "zkouška" if args.dry_run else "ne" if bad else "ano", "proc_ne": "; ".join(bad),
               **{k: round(v, 4) for k, v in r.items()}, "minut": round((time.time() - t0) / 60, 1)}
        print("\n".join(f"  {k}: {v}" for k, v in row.items()), flush=True)
        if args.dry_run:
            return
        rep = ROOT / "reports/model_refresh.csv"
        pd.DataFrame([row]).to_csv(rep, mode="a", header=not rep.exists(), index=False)
        if bad:
            meta["rejected"] = {"window": window, "matches": n}
            log("nové modely neprošly, zůstávají předchozí: " + "; ".join(bad))
        else:
            hand_over()
            meta = {"window": window, "matches": n, "at": int(time.time())}
            log("nové modely předány poradci (projeví se při příštím spuštění hry)")
        META.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    finally:
        shutil.rmtree(S, ignore_errors=True)


if __name__ == "__main__":
    main()
