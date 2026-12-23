"""Kontroly 3 a 4 fáze D: pomáhají návrhy výměn a jsou stabilní?

Hráči s aspoň 6 hrami za stejného hrdinu. Z prvních 5 her se podle src/builds.py složí návrhy výměn. V pozdějších hrách
stejných hráčů (jen zápasy, na kterých se model neučil) se porovná výsledek nákupů navrženého a nahrazovaného předmětu:
reziduum r proti průměru strata (hrdina × tier × 5 min × šance na výhru). Srovnání: náhodná přípustná výměna.
WPA je ze starší verze (--wpa-rev) spočítané ze stejných zápasů jako model.

    python scripts/build_check.py context    # rysy nákupů (dávky, dá se navázat)
    python scripts/build_check.py test       # kontroly → reports/build_check.csv
"""
from __future__ import annotations

import argparse
import ctypes
import pathlib
import sys
import time

import duckdb
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import advisor  # noqa: E402
import build_context  # noqa: E402
import builds  # noqa: E402
import context_model as cm  # noqa: E402
import postgame_check as pc  # noqa: E402

DIR = ROOT / "data/postgame/build_check"
EARLY = 5


def free_gb() -> float:
    class M(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(k, ctypes.c_ulonglong) for k in "abcdefg"]
    m = M(len=ctypes.sizeof(M))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.b / 2**30


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("SET threads=2; SET memory_limit='900MB'; SET temp_directory='data/duckdb_tmp'; "
                "SET preserve_insertion_order=false")
    return con


def make_context(batches: int, first: int = 0) -> None:
    """`first`: začít od téhle dávky; druhý proces tak může zároveň počítat konec."""
    DIR.mkdir(parents=True, exist_ok=True)
    games = DIR / "games.parquet"
    if not games.exists():
        con = connect()
        con.execute(f"""COPY (
          SELECT * FROM (
            SELECT match_id, account_id, hero_id, start_time,
                   row_number() OVER (PARTITION BY account_id, hero_id ORDER BY start_time) game,
                   count(*) OVER (PARTITION BY account_id, hero_id) n_games,
                   match_id IN (SELECT match_id FROM 'data/context/*.parquet') seen
            FROM 'data/raw/*.parquet') WHERE n_games > {EARLY}) TO '{games.as_posix()}'""")
        con.close()
    for k in range(first, batches):
        out = DIR / f"ctx_{k:02d}.parquet"
        if out.exists():
            continue
        while free_gb() < 1.0:
            time.sleep(10)
        con = connect()
        part = DIR / f"part{first or ''}.parquet"
        con.execute(f"COPY (SELECT * FROM 'data/raw/*.parquet' SEMI JOIN '{games.as_posix()}' USING (match_id) "
                    f"WHERE match_id % {batches} = {k}) TO '{part.as_posix()}'")
        con.close()
        n_m, n_q = build_context.build_chunk(part.as_posix(), out, "900MB", 2, games.as_posix())
        pc.log(f"{k + 1}/{batches}: {n_m:,} zápasů, {n_q:,} nákupů, volná paměť {free_gb():.1f} GB")
    (DIR / f"part{first or ''}.parquet").unlink(missing_ok=True)


def load_buys(a: advisor.Assets) -> pd.DataFrame:
    """Nákupy tieru 2–4 vybraných hráčů bez součástek, které se hned změnily ve vylepšení; jen první nákup ve hře."""
    f = DIR / "buys.parquet"
    if not f.exists():
        con = connect()
        con.execute("CREATE TABLE parts (parent UINTEGER, part UINTEGER)")
        con.executemany("INSERT INTO parts VALUES (?, ?)", [(i, c) for i, cs in a.parts.items() for c in cs])
        con.execute(f"""
        CREATE TABLE b AS
        SELECT g.match_id, g.account_id, g.hero_id, g.game, g.seen, x[1]::INT t_buy, x[2]::INT sold, x[3]::UINTEGER item_id
        FROM 'data/raw/*.parquet' r JOIN '{(DIR / 'games.parquet').as_posix()}' g USING (match_id, account_id),
             unnest(list_zip(r."items.game_time_s", r."items.sold_time_s", r."items.item_id")) u(x) WHERE x[1] > 0""")
        con.execute(f"""COPY (
          SELECT match_id, account_id, hero_id, game, seen, item_id, min(t_buy) - 1 t FROM b
          JOIN read_csv('data/tags/items.csv') i USING (item_id)
          WHERE i.tier BETWEEN 2 AND 4 AND NOT EXISTS (
            SELECT 1 FROM b p JOIN parts ON parts.parent = p.item_id AND parts.part = b.item_id
            WHERE p.match_id = b.match_id AND p.account_id = b.account_id AND b.sold > 0 AND abs(p.t_buy - b.sold) <= 1)
          GROUP BY ALL) TO '{f.as_posix()}'""")
        con.close()
    b = pd.read_parquet(f)
    b["key"] = b.account_id.astype("int64") * 1000 + b.hero_id
    return b


def score_alts(a: advisor.Assets, rows: pd.DataFrame, elig: pd.DataFrame, chunk: int = 40_000) -> pd.DataFrame:
    """diff = skóre náhrady − skóre koupeného předmětu ve chvíli nákupu; jen náhrady, které šly koupit."""
    items = a.items   # kódy předmětů musí být ty, se kterými se učil model
    pos = {i: k for k, i in enumerate(items.index)}
    pro = a.pro.reset_index()
    pro = pro[pro.item_id.isin(pos)]
    lift = np.zeros((256, 256, len(pos)), np.float32)
    lift[pro.hero_id, pro.enemy_id, pro.item_id.map(pos)] = np.clip(np.log(pro.lift), -1, 1)
    team = pc.team_matrix(items, a.mu.team)
    need = DIR / "need.parquet"
    rows[["match_id", "account_id", "item_id", "t"]].to_parquet(need)
    con = connect()
    src = (DIR / "ctx_*.parquet").as_posix()
    cond = f"(x.match_id, x.account_id, x.item_id, x.t) IN (SELECT (match_id, account_id, item_id, t) FROM '{need.as_posix()}')"
    df = cm.load(con, 0, where=cond, src=src)
    df[cm.CTX] = df[cm.CTX].astype(np.float32)
    extra = con.execute(f"SELECT x.match_id, x.hero_id, x.item_id, x.t, any_value(x.account_id) account_id, "
                        f"any_value(x.enemy_heroes) enemy_heroes, any_value(x.owned_items) owned FROM '{src}' x "
                        f"WHERE {cond} GROUP BY 1, 2, 3, 4").df()
    con.close()
    df = df.merge(extra, on=["match_id", "hero_id", "item_id", "t"]).merge(
        rows[["match_id", "account_id", "item_id", "key", "game"]], on=["match_id", "account_id", "item_id"])
    pc.log(f"hodnotím {len(df):,} nákupů")
    out = []

    def combo(part: pd.DataFrame, ids: np.ndarray) -> np.ndarray:
        X = cm.features(part[cm.CTX].to_numpy(np.float32), part.hero_id.map(a.hero_codes).to_numpy(float), ids, items)
        hero = part.hero_id.to_numpy().astype(int)
        hw = np.array([a.hero_wpa.get(k, a.global_wpa.get(k[1], 0.0)) for k in zip(hero, ids.tolist())])
        en = np.stack(part.enemy_heroes.to_numpy()).astype(int)
        p = lift[hero[:, None], en, pd.Series(ids).map(pos).to_numpy()[:, None]].sum(1)
        e = team[en, pd.Series(ids).map(pos).to_numpy()[:, None]].sum(1)
        return 100 * (advisor.COMBO_W["hero"] * hw + advisor.COMBO_W["ctx"] * a.model.predict(X) + advisor.COMBO_W["team"] * e
                      + advisor.PRO_W * p)
    hidden = {i: {i} | a.parts.get(i, set()) for i in items.index}
    for lo in range(0, len(df), chunk):
        part = df.iloc[lo:lo + chunk].reset_index(drop=True)
        own = pd.DataFrame([(i, h) for i, o in enumerate(part.owned) for x in o for h in hidden.get(x, ())],
                           columns=["row", "alt"]).drop_duplicates()
        c = part[["key", "game", "item_id"]].reset_index(names="row").merge(elig[["key", "item_id", "alt"]],
                                                                            on=["key", "item_id"])
        c = c.merge(own, on=["row", "alt"], how="left", indicator=True)
        c = c[c._merge == "left_only"].drop(columns="_merge")
        base = combo(part, part.item_id.to_numpy())
        c["diff"] = combo(part.iloc[c.row], c.alt.to_numpy()) - base[c.row.to_numpy()]
        out.append(c.drop(columns="row"))
    return pd.concat(out, ignore_index=True)


def test(wpa_rev: str) -> None:
    rng = np.random.default_rng(0)
    a = pc.old_assets(wpa_rev)
    items = a.items
    b = load_buys(a)
    b = b[b.item_id.isin(items.index)]
    heroes = b.drop_duplicates("key").set_index("key").hero_id
    pick = builds.pick_rates()
    pc.log(f"{len(heroes):,} dvojic hráč × hrdina, {b.drop_duplicates(['key', 'game']).shape[0]:,} her")

    # návrhy z prvních 5, 6 a 7 her
    windows = (EARLY, EARLY + 1, EARLY + 2)
    n_games = b.groupby("key").game.max()
    elig = {(w, s): builds.eligible(builds.shares(b[b.game <= w]), items, pick, a.parts, heroes, s)
            for w in windows for s in (True, False)}
    allel = pd.concat([e[["key", "item_id", "alt"]] for e in elig.values()]).drop_duplicates()
    rows = b[b.game <= windows[-1]].merge(allel[["key", "item_id"]].drop_duplicates(), on=["key", "item_id"])
    cand = score_alts(a, rows, allel)
    sug = {k: builds.suggest(cand[cand.game <= k[0]], e) for k, e in elig.items()}

    # pozdější hry na nových zápasech
    late = b[(b.game > EARLY) & ~b.seen]
    con = connect()
    con.register("late", late[["match_id", "account_id", "hero_id", "item_id", "t"]])
    r = con.execute("""SELECT l.match_id, l.account_id, l.item_id, l.t, w.tier, w.pre_wp, w.won - w.pre_wp r
      FROM late l JOIN 'data/purchase_wp/*.parquet' w USING (match_id, hero_id, item_id, t)""").df()
    late = late.merge(r, on=["match_id", "account_id", "item_id", "t"])
    late["d"] = 100 * (late.r - late.groupby(cm.strata(late)).r.transform("mean"))
    pc.log(f"pozdější hry: {len(late):,} nákupů z {late.match_id.nunique():,} zápasů")

    res = []
    for same_slot, name in ((True, "stejný typ předmětu"), (False, "libovolný typ")):
        s, e = sug[(EARLY, same_slot)], elig[(EARLY, same_slot)]
        has = s.key.nunique() / max(1, (n_games >= EARLY).sum())
        old = late.merge(s[["key", "item_id"]].drop_duplicates(), on=["key", "item_id"]).assign(g="old")
        new = late.merge(s[["key", "alt"]].drop_duplicates().rename(columns={"alt": "item_id"}),
                         on=["key", "item_id"]).assign(g="new")
        pairs = e.merge(s[["key", "item_id"]].drop_duplicates(), on=["key", "item_id"])[["key", "alt"]].drop_duplicates()
        pairs = pairs.merge(s[["key", "alt"]], on=["key", "alt"], how="left", indicator=True)
        rnd = late.merge(pairs[pairs._merge == "left_only"][["key", "alt"]].rename(columns={"alt": "item_id"}),
                         on=["key", "item_id"]).assign(g="rnd")
        x = pd.concat([old, new, rnd], ignore_index=True)
        d, g = x.d.to_numpy(), x.g.to_numpy()

        def mean(w, k):
            m = g == k
            return np.average(d[m], weights=w[m] + 1e-12)
        for label, f in (("navržený − nahrazovaný", lambda w: mean(w, "new") - mean(w, "old")),
                         ("náhodná výměna − nahrazovaný", lambda w: mean(w, "rnd") - mean(w, "old")),
                         ("navržený − náhodná výměna", lambda w: mean(w, "new") - mean(w, "rnd"))):
            est, se = pc.boot(x, f, rng)
            res.append({"varianta": name, "srovnani": label, "rozdil_pb": est, "se_pb": se, "z": est / se,
                        "n_navrzeny": len(new), "n_nahrazovany": len(old), "n_nahodny": len(rnd),
                        "hracu_s_navrhem": has, "predpoved_pb": s["diff"].mean()})
    out = pd.DataFrame(res)
    out.to_csv(ROOT / "reports/build_check.csv", index=False)
    print(out.to_string(index=False, float_format=lambda v: f"{v:.2f}"))

    # kontrola 4: co s návrhem udělá další hra
    for w in windows[1:]:
        s0, s1 = sug[(EARLY, True)], sug[(w, True)]
        ok = n_games[n_games >= w].index
        s0, s1 = s0[s0.key.isin(ok)], s1[s1.key.isin(ok)]
        keep = s0.merge(s1, on=["key", "item_id", "alt"])
        back = s0.merge(s1, left_on=["key", "item_id", "alt"], right_on=["key", "alt", "item_id"])
        print(f"po {w - EARLY}. další hře: z {len(s0):,} návrhů zůstalo {len(keep) / len(s0):.0%}, obrátilo se {len(back)}")
    pc.log("hotovo")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("context", "test"))
    ap.add_argument("--batches", type=int, default=60)
    ap.add_argument("--first", type=int, default=0)
    ap.add_argument("--wpa-rev", default="db6fef5")
    args = ap.parse_args()
    make_context(args.batches, args.first) if args.what == "context" else test(args.wpa_rev)
