"""Podklady pro plánovač buildu (src/build_planner.py): hodnota předmětu u hrdiny podle fáze hry a co spolu lidé nekupují.

- data/models/build_values.parquet: hero_id, item_id, ph (0–10, 10–20, 20–30, 30+ min), v = průměr (výhra − šance před nákupem),
  smrštěný k hodnotě předmětu u všech hrdinů, share = podíl her hrdiny s předmětem.
- data/models/build_pairs.parquet: hero_id, i, j, l = ln(lift) společného nákupu; jen dvojice pod nulou.
- data/models/build_ref.parquet: hero_id, level (utracené souly / 800), v = obvyklý součet hodnot.
- data/models/build_pace.parquet: net worth hrdiny po 3 minutách; build_mix.parquet: strop podílu útraty v typu předmětů.

    python scripts/build_plan_data.py            # vše (~40 s)
    python scripts/build_plan_data.py --check    # naučit na sudých zápasech, měřit na lichých → reports/build_plan_check.csv
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time

import duckdb
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import build_matchups as bm  # noqa: E402
import build_planner as bp  # noqa: E402

K_ITEM, K_HERO = 2000, 500


def connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute(f"SET threads=6; SET memory_limit='2500MB'; SET temp_directory='{(ROOT / 'data/duckdb_tmp').as_posix()}'; "
                "SET preserve_insertion_order=false")
    con.execute(f"""CREATE TABLE w AS SELECT match_id, hero_id, item_id, any_value(tier)::TINYINT tier, min(t)::INT t,
      any_value(won)::FLOAT - arg_min(pre_wp, t)::FLOAT r, arg_min(pre_wp, t)::FLOAT wp
      FROM '{(ROOT / 'data/purchase_wp/*.parquet').as_posix()}' WHERE tier <= 4 GROUP BY ALL""")
    return con


def tables(con: duckdb.DuckDBPyConnection, where: str = "true") -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    h = con.execute(f"SELECT hero_id, item_id, tier, least(t // 600, 3) ph, sum(r) s, count(*) n FROM w WHERE {where} GROUP BY ALL").df()
    i = h.groupby(["item_id", "ph"])[["s", "n"]].sum()
    h = h.merge((i.s / (i.n + K_ITEM)).rename("m").reset_index(), on=["item_id", "ph"])
    h["v"] = (h.s + K_HERO * h.m) / (h.n + K_HERO)
    games = con.execute(f"SELECT hero_id, count(DISTINCT match_id) g FROM w WHERE {where} GROUP BY 1").df()
    h = h.merge(games, on="hero_id")
    h["share"] = h.groupby(["hero_id", "item_id"]).n.transform("sum") / h.g
    con.register("games", games)
    pairs = con.execute(f"""WITH s AS (SELECT * FROM w WHERE tier >= 2 AND {where} AND match_id % 8 < 4),
      c AS (SELECT hero_id, item_id, count(*) n FROM s GROUP BY ALL), g AS (SELECT hero_id, count(DISTINCT match_id) g FROM s GROUP BY 1),
      p AS (SELECT a.hero_id, a.item_id i, b.item_id j, count(*) n FROM s a JOIN s b ON a.match_id = b.match_id
            AND a.hero_id = b.hero_id AND a.item_id <> b.item_id GROUP BY ALL)
      SELECT x.hero_id, x.item_id i, y.item_id j, ln((coalesce(p.n, 0) + 5) / (x.n * y.n / g.g + 5))::FLOAT l
      FROM c x JOIN c y ON x.hero_id = y.hero_id AND x.item_id <> y.item_id JOIN g ON g.hero_id = x.hero_id
      LEFT JOIN p ON p.hero_id = x.hero_id AND p.i = x.item_id AND p.j = y.item_id
      WHERE ln((coalesce(p.n, 0) + 5) / (x.n * y.n / g.g + 5)) < 0""").df()
    con.register("vv", h[["hero_id", "item_id", "ph", "v"]])
    con.execute(f"CREATE OR REPLACE TEMP TABLE costs AS SELECT item_id, cost FROM '{(ROOT / 'data/tags/items.csv').as_posix()}'")
    ref = con.execute(f"""SELECT hero_id, (cum // 800)::INT AS level, avg(vs) v, count(*) n FROM (
      SELECT w.hero_id, sum(v) OVER o vs, sum(cost) OVER o cum FROM w JOIN vv ON vv.hero_id = w.hero_id AND vv.item_id = w.item_id
        AND vv.ph = least(w.t // 600, 3) JOIN costs c ON c.item_id = w.item_id WHERE {where}
      WINDOW o AS (PARTITION BY match_id, w.hero_id ORDER BY t, w.item_id)) GROUP BY ALL HAVING n >= 200""").df()
    return h[["hero_id", "item_id", "tier", "ph", "v", "n", "share"]], pairs, ref


def pace(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Medián net worth hrdiny po 3 minutách (pro hráče bez vlastních her)."""
    return con.execute(f"""SELECT hero_id, ts AS t, median(nw) nw FROM (SELECT hero_id, unnest("stats.time_stamp_s") ts,
      unnest("stats.net_worth") nw FROM '{(ROOT / 'data/raw/*.parquet').as_posix()}' WHERE match_id % 8 = 0)
      WHERE ts % 180 = 0 GROUP BY ALL HAVING count(*) >= 200 ORDER BY 1, 2""").df()


def mix(con: duckdb.DuckDBPyConnection, where: str = "true") -> pd.DataFrame:
    """Podíl útraty v typu předmětů, přes který jde jen pětina her hrdiny (hry s útratou aspoň 20 tisíc)."""
    return con.execute(f"""WITH s AS (SELECT match_id, hero_id, slot, sum(cost) c FROM w JOIN
        '{(ROOT / 'data/tags/items.csv').as_posix()}' USING (item_id) WHERE {where} AND match_id % 8 < 4 GROUP BY ALL),
      t AS (SELECT *, sum(c) OVER (PARTITION BY match_id, hero_id) tot FROM s),
      f AS (SELECT DISTINCT match_id, hero_id, tot, unnest(['weapon', 'spirit', 'vitality']) slot FROM t WHERE tot >= 20000)
      SELECT f.hero_id, f.slot, quantile_cont(coalesce(t.c, 0) / f.tot, 0.8) cap FROM f LEFT JOIN t USING (match_id, hero_id, slot)
      GROUP BY ALL""").df()


def check(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Plán z poloviny zápasů; na druhé polovině porovná hráče, kteří se plánu drželi víc a méně (stejný hrdina, útrata i šance)."""
    vals, pairs, ref = tables(con, "match_id % 2 = 0")
    d = bp.Data(vals, pairs, ref, pace(con), mix(con, "match_id % 2 = 0"))
    items = pd.read_csv(ROOT / "data/tags/items.csv").set_index("item_id")
    rows = []
    for hero in sorted(vals.hero_id.unique()):
        plan = bp.plan(d, items, bp.load_parts(), int(hero), bp.pace_of(d, int(hero)))
        rows += [{"hero_id": int(hero), "item_id": s["item_id"], "gain": plan["gain_pb"]} for s in plan["steps"]]
    pl = pd.DataFrame(rows)
    con.register("plan", pl)
    out = []
    for name, a, b in (("0–10 min", 0, 600), ("0–20 min", 0, 1200), ("0–30 min", 0, 1800)):
        con.execute(f"""CREATE OR REPLACE TEMP TABLE z AS SELECT match_id, hero_id, arg_min(r, t) r, arg_min(wp, t) wp, sum(cost) c,
          sum(if(p.item_id IS NULL, 0, cost)) / sum(cost) ov FROM w JOIN costs USING (item_id) LEFT JOIN plan p USING (hero_id, item_id)
          WHERE match_id % 2 = 1 AND t >= {a} AND t < {b} GROUP BY ALL HAVING count(*) >= 3""")
        con.execute("""CREATE OR REPLACE TEMP TABLE y AS SELECT match_id, ov, r - avg(r) OVER p d, ov - avg(ov) OVER p x FROM z
          WINDOW p AS (PARTITION BY hero_id, c // 1600, least(floor(wp * 5), 4))""")
        _, e, se = bm.regress(con, "y", "d", ["x"])[0]
        dec = con.execute("SELECT 100 * avg(d), avg(ov) FROM (SELECT *, ntile(5) OVER (ORDER BY x) q FROM y) GROUP BY q ORDER BY q").fetchall()
        out.append({"usek": name, "pb_za_celou_shodu": 100 * e, "se": 100 * se, "z": e / se, "prumerna_shoda": con.execute("SELECT avg(ov) FROM y").fetchall()[0][0],
                    "petiny_pb": " ".join(f"{x:+.2f}" for x, _ in dec), "petiny_shoda": " ".join(f"{x:.2f}" for _, x in dec)})
    res = pd.DataFrame(out)
    print("odhad planu proti obvyklemu buildu, median pres hrdiny: %.1f pb" % pl.groupby("hero_id").gain.first().median())
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    con = connect()
    if args.check:
        res = check(con)
        res.to_csv(ROOT / "reports/build_plan_check.csv", index=False)
        print(res.to_string(index=False, float_format=lambda v: f"{v:.2f}"), f"({time.time() - t0:.0f} s)")
        return
    vals, pairs, ref = tables(con)
    out = ROOT / "data/models"
    bm.save(vals, out / "build_values.parquet")
    bm.save(pairs, out / "build_pairs.parquet")
    bm.save(ref, out / "build_ref.parquet")
    bm.save(mix(con), out / "build_mix.parquet")
    bm.save(pace(con), out / "build_pace.parquet")
    print(f"hodnoty {len(vals):,}, dvojice {len(pairs):,}, reference {len(ref):,} ({time.time() - t0:.0f} s)")


if __name__ == "__main__":
    main()
