"""Vliv soupeřů na hodnotu předmětu: nepřátelé v týmu a soupeři na lince (PLAN_MATCHUP.md, bod 1).

- team: předmět × nepřátelský hrdina kdekoli v týmu. O kolik je výsledek nákupu (výhra − šance před nákupem) lepší než obecně
  u předmětu i u nepřítele (dvoucestné odečtení uvnitř tieru), smrštěno k nule podle šumu.
- lane: předmět × soupeř na lince. Pro výhru se zvláštní vliv linky neprokázal (je zašuměná), proto se měří na soulech: o kolik
  předmět koupený do 9. minuty změní náskok nad dvojicí soupeřů na lince do snímku o 3–6 min později. lane_item = totéž obecně.

    python scripts/build_matchups.py             # data/models/matchups.parquet + matchups_meta.json
    python scripts/build_matchups.py --check     # naučit na sudých zápasech, měřit na lichých → reports/matchup_check.csv
"""
from __future__ import annotations

import argparse
import json
import pathlib
import time

import duckdb
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
TAU_TEAM = 0.0022    # sd skutečného vlivu nepřítele (dvě nezávislé půlky, 23. 12. 2026)
TAU_LANE = 20.0      # soulů
LANE_UNTIL = 540     # s; nákupy do 9. minuty
FOLDS = 50


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(f"SET threads=6; SET memory_limit='3GB'; SET temp_directory='{(ROOT / 'data/duckdb_tmp').as_posix()}'; "
                "SET preserve_insertion_order=false")
    raw, wp = (ROOT / "data/raw/*.parquet").as_posix(), (ROOT / "data/purchase_wp/*.parquet").as_posix()
    snap = ", ".join(f'list_extract("stats.net_worth", list_position("stats.time_stamp_s", {t}))::INT n{t}'
                     for t in (180, 360, 540, 720))
    con.execute(f"""
    CREATE TABLE pl AS SELECT match_id, hero_id, (team = 'Team0')::INT tm, assigned_lane lane, {snap} FROM '{raw}'
    SEMI JOIN (SELECT match_id FROM '{raw}' GROUP BY 1 HAVING count(*) = 12) USING (match_id);
    CREATE TABLE buys AS SELECT *, r - avg(r) OVER (PARTITION BY hero_id, tier, t // 300, least(floor(wp * 10), 9)) d FROM (
      SELECT match_id, hero_id, item_id, any_value(tier)::TINYINT tier, min(t)::INT t, arg_min(pre_wp, t)::FLOAT wp,
             any_value(won)::FLOAT - arg_min(pre_wp, t)::FLOAT r FROM '{wp}' WHERE tier <= 4 GROUP BY ALL);
    CREATE TABLE foe AS SELECT a.match_id, a.hero_id, b.hero_id enemy_id, a.lane = b.lane AS on_lane
    FROM pl a JOIN pl b ON a.match_id = b.match_id AND a.tm <> b.tm;
    CREATE TABLE lead AS SELECT a.match_id, a.hero_id, {', '.join(f'any_value(a.n{t}) - avg(b.n{t}) d{t}' for t in (180, 360, 540, 720))}
    FROM pl a JOIN pl b ON a.match_id = b.match_id AND a.tm <> b.tm AND a.lane = b.lane GROUP BY ALL HAVING count(*) = 2;
    CREATE TABLE gain AS SELECT * EXCLUDE (g, base), g - avg(g) OVER (PARTITION BY hero_id, tier, t // 60, round(base / 500)) gd FROM (
      SELECT match_id, hero_id, item_id, tier, t, r,
             CASE WHEN t < 180 THEN 0 WHEN t < 360 THEN d180 ELSE d360 END base,
             CASE WHEN t < 180 THEN d360 WHEN t < 360 THEN d540 ELSE d720 END - base g
      FROM buys JOIN lead USING (match_id, hero_id) WHERE t < {LANE_UNTIL} AND tier <= 3) WHERE g IS NOT NULL
    """)
    return con


def center(x: pd.DataFrame, tau: float) -> pd.DataFrame:
    """Odečte obecnou sílu předmětu a nepřítele uvnitř tieru a smrští k nule: sloupec b."""
    for _ in range(6):
        for keys in (["item_id"], ["tier", "enemy_id"]):
            g = x.assign(z=x.m * x.n).groupby(keys)[["z", "n"]].transform("sum")
            x["m"] -= g.z / g.n
    x["b"] = x.m * tau**2 / (tau**2 + x.v0 / x.n)
    return x[x.n >= 100][["item_id", "enemy_id", "b", "n"]]


def effects(con: duckdb.DuckDBPyConnection, where: str = "true") -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, float]:
    """(team, lane, lane_item, šance na výhru za 1 soul náskoku na lince)."""
    team = center(con.execute(f"""SELECT item_id, tier, enemy_id, count(*) n, avg(r) m, var_pop(r) v0
      FROM buys JOIN foe USING (match_id, hero_id) WHERE {where} GROUP BY ALL""").df(), TAU_TEAM)
    lane = center(con.execute(f"""SELECT item_id, tier, enemy_id, count(*) n, avg(gd) m, var_pop(gd) v0
      FROM gain JOIN foe USING (match_id, hero_id) WHERE on_lane AND {where} GROUP BY ALL""").df(), TAU_LANE)
    item = con.execute(f"SELECT item_id, avg(gd) b, count(*) n FROM gain WHERE {where} GROUP BY 1 HAVING n >= 1000").df()
    per_soul = con.execute(f"SELECT regr_slope(r, gd) FROM gain WHERE {where}").fetchall()[0][0]
    return team, lane, item, per_soul


def regress(con: duckdb.DuckDBPyConnection, table: str, y: str, xs: list[str]) -> list[tuple[str, float, float]]:
    """Lineární regrese přes DuckDB, SE jackknifem po skupinách zápasů."""
    al = ["1.0", *xs]
    k = len(al)
    ex = [f"sum(({a}) * ({b}))" for i, a in enumerate(al) for b in al[i:]] + [f"sum(({a}) * ({y}))" for a in al]
    m = np.array(con.execute(f"SELECT {', '.join(ex)} FROM {table} GROUP BY hash(match_id) % {FOLDS}").fetchall(), float)

    def solve(s: np.ndarray) -> np.ndarray:
        a = np.zeros((k, k))
        a[np.triu_indices(k)] = s[:k * (k + 1) // 2]
        return np.linalg.solve(a + np.triu(a, 1).T, s[k * (k + 1) // 2:])
    est, jk = solve(m.sum(0)), np.array([solve(m.sum(0) - x) for x in m])
    se = np.sqrt((len(m) - 1) / len(m) * ((jk - jk.mean(0)) ** 2).sum(0))
    return [(x, float(est[i + 1]), float(se[i + 1])) for i, x in enumerate(xs)]


def check(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    team, lane, item, per_soul = effects(con, "match_id % 2 = 0")
    for name, df in (("e_team", team), ("e_lane", lane), ("e_item", item)):
        con.register(name, df)
    con.execute("""CREATE TABLE x_win AS SELECT match_id, t, any_value(d) d, sum(coalesce(b, 0)) team
      FROM buys JOIN foe USING (match_id, hero_id) LEFT JOIN e_team USING (item_id, enemy_id)
      WHERE match_id % 2 = 1 GROUP BY match_id, hero_id, item_id, t""")
    con.execute("""CREATE TABLE x_lane AS SELECT match_id, any_value(gd) gd, sum(coalesce(l.b, 0)) lane, any_value(i.b) item
      FROM gain JOIN foe USING (match_id, hero_id) LEFT JOIN e_lane l USING (item_id, enemy_id) JOIN e_item i USING (item_id)
      WHERE on_lane AND match_id % 2 = 1 GROUP BY match_id, hero_id, item_id, t""")
    rows = []
    for what, tab, y, xs in (("výhra, celá hra", "x_win", "d", ["team"]),
                             ("výhra, do 20. min", "(SELECT * FROM x_win WHERE t < 1200)", "d", ["team"]),
                             ("výhra, po 20. min", "(SELECT * FROM x_win WHERE t >= 1200)", "d", ["team"]),
                             ("souly na lince", "x_lane", "gd", ["lane", "item"])):
        rows += [{"co": what, "clen": x, "sklon": e, "se": s, "z": e / s} for x, e, s in regress(con, tab, y, xs)]
    rows.append({"co": "pb výhry na 1000 soulů náskoku", "clen": "", "sklon": 1e5 * per_soul})
    return pd.DataFrame(rows)


def save(df: pd.DataFrame, path: pathlib.Path) -> None:
    """Přes dočasný soubor: poradce může zrovna číst."""
    tmp = path.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    con = connect()
    if args.check:
        res = check(con)
        res.to_csv(ROOT / "reports/matchup_check.csv", index=False)
        print(res.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
        return
    team, lane, item, per_soul = effects(con)
    out = pd.concat([team.assign(kind="team"), lane.assign(kind="lane"), item.assign(kind="lane_item", enemy_id=0)])
    save(out, ROOT / "data/models/matchups.parquet")
    (ROOT / "data/models/matchups_meta.json").write_text(json.dumps(
        {"per_soul": per_soul, "matches": con.execute("SELECT count(DISTINCT match_id) FROM pl").fetchall()[0][0],
         "lane_until": LANE_UNTIL, "at": int(time.time())}), encoding="utf-8")
    print(f"tým {len(team):,} dvojic, linka {len(lane):,}, předměty na lince {len(item)}; {1e5 * per_soul:.2f} pb na 1000 soulů "
          f"({time.time() - t0:.0f} s)")


if __name__ == "__main__":
    main()
