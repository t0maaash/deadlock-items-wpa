"""Srovnávací hodnoty pro rozbor po zápase (fáze B z PLAN_POSTGAME.md).

    python scripts/build_postgame_ref.py [--pct 25]

- data/models/postgame_timing.parquet: kdy hráči stejného hrdiny kupují předmět (kvantily času prvního nákupu),
- data/models/postgame_bench.parquet: kvantily net worth, smrtí, farmy, poškození a neutracených soulů podle hrdiny
  v časech snímků (data je mají po 3–5 min),
- data/tags/components.csv: součástky předmětů (používá i živý poradce).

Vzorek zápasů z data/raw (všechny ranky). Hráčova volba buildu ani výsledek se tu nehodnotí.
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import duckdb

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import lake  # noqa: E402

QS = [0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95]
METRICS = ("net_worth", "deaths", "kills", "creep_kills", "neutral_kills", "player_damage", "player_damage_taken",
           "unspent")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pct", type=int, default=25, help="kolik procent zápasů použít")
    args = ap.parse_args()
    con = duckdb.connect()
    con.execute("SET threads=3; SET memory_limit='2GB'; SET temp_directory='data/duckdb_tmp'; "
                "SET preserve_insertion_order=false; INSTALL httpfs; LOAD httpfs")
    lake.create_views(con)
    con.execute("CREATE TABLE it AS SELECT id, class_name, name, item_tier tier, cost::BIGINT cost, component_items "
                "FROM assets.items WHERE type = 'upgrade'")
    con.execute(f"""COPY (
      SELECT a.id item_id, b.id component_id, a.name, b.name component
      FROM it a, unnest(a.component_items) u(x) JOIN it b ON b.class_name = x ORDER BY a.name, b.name
    ) TO '{(ROOT / 'data/tags/components.csv').as_posix()}' (HEADER)""")
    con.execute(f"""
    CREATE VIEW raw AS SELECT * FROM '{(ROOT / 'data/raw').as_posix()}/*.parquet'
    WHERE game_mode = 'Normal' AND hash(match_id::VARCHAR || 'ref') % 100 < {args.pct}""")
    con.execute("""
    CREATE TABLE buys AS
    SELECT r.match_id, r.account_id, r.hero_id, x[1]::INT t, x[2]::INT sold, i.id item_id, i.cost
    FROM raw r, unnest(list_zip(r."items.game_time_s", r."items.sold_time_s", r."items.item_id")) u(x)
    JOIN it i ON i.id = x[3] WHERE x[1] > 0""")
    n = con.execute("SELECT count(DISTINCT match_id) FROM buys").fetchall()[0][0]
    print(f"{n:,} zápasů")
    if not n:
        sys.exit("žádné zápasy – zkontrolujte název herního režimu v data/raw")
    out = (ROOT / "data/models").as_posix()
    con.execute(f"""COPY (
      SELECT hero_id, item_id, count(*) n, quantile_cont(t, {QS}) q
      FROM (SELECT match_id, account_id, hero_id, item_id, min(t) t FROM buys GROUP BY ALL)
      GROUP BY 1, 2 HAVING count(*) >= 100
    ) TO '{out}/postgame_timing.parquet'""")
    con.execute("""
    CREATE TABLE snaps AS
    SELECT match_id, account_id, hero_id, unnest("stats.time_stamp_s")::INT ts, unnest("stats.net_worth")::INT net_worth,
           unnest("stats.deaths")::INT deaths, unnest("stats.kills")::INT kills,
           unnest("stats.creep_kills")::INT creep_kills, unnest("stats.neutral_kills")::INT neutral_kills,
           unnest("stats.player_damage")::INT player_damage, unnest("stats.player_damage_taken")::INT player_damage_taken
    FROM raw""")
    con.execute("DELETE FROM snaps WHERE NOT (ts IN (180, 360, 540, 720, 900) OR (ts > 900 AND ts % 300 = 0))")
    con.execute("""
    CREATE TABLE spend AS
    SELECT match_id, account_id, t, sum(sum(c)) OVER (PARTITION BY match_id, account_id ORDER BY t) sp FROM (
      SELECT match_id, account_id, t, cost c FROM buys
      UNION ALL SELECT match_id, account_id, sold, -cost FROM buys WHERE sold > 0) GROUP BY match_id, account_id, t""")
    con.execute("""
    CREATE TABLE full_snaps AS
    SELECT s.*, s.net_worth - coalesce(p.sp, 0) unspent
    FROM snaps s ASOF LEFT JOIN spend p
      ON s.match_id = p.match_id AND s.account_id = p.account_id AND s.ts >= p.t""")
    con.execute(f"""COPY (
      SELECT hero_id, ts, count(*) n, {", ".join(f"quantile_cont({m}, {QS}) {m}" for m in METRICS)}
      FROM full_snaps GROUP BY 1, 2 HAVING count(*) >= 200
    ) TO '{out}/postgame_bench.parquet'""")
    print(con.execute(f"""SELECT ts, sum(n) n, median(net_worth[4]) nw, median(unspent[2]) unspent_p10,
      median(unspent[4]) unspent_med, median(unspent[6]) unspent_p90, median(deaths[4]) smrti
      FROM '{out}/postgame_bench.parquet' GROUP BY 1 ORDER BY 1 LIMIT 12""").df().to_string(index=False))


if __name__ == "__main__":
    main()
