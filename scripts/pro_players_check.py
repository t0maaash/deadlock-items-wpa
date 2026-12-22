"""Porovnání: nákupy jen hráčů Ascendant/Eternus vs. všechny nákupy v zápasech s průměrným rankem Ascendant+.

Bez dotazů do API: hry hráčů z data/pro/ranks.json v lokálních data/raw. Úroveň předmět × nepřítel,
lift = (koupě + K) / (očekávané koupě + K), očekávání = míra nákupu předmětu u téhož hrdiny a ve stejném
vzorku (odstraní vliv výběru hrdinů). Oba vzorky se počítají stejně a porovnají s reports/counter_matrix.csv
na stejných dvojicích; rozdíl korelací má bootstrap interval (převzorkování předmětů).

    python scripts/pro_players_check.py      -> reports/pro_players_check.csv
"""
from __future__ import annotations

import json
import pathlib

import duckdb
import numpy as np
import pandas as pd

from pro_check import wcorr

ROOT = pathlib.Path(__file__).resolve().parents[1]
K = 20


def lifts(con: duckdb.DuckDBPyConnection, where: str) -> tuple[pd.DataFrame, int]:
    con.execute(f"""
      CREATE OR REPLACE TEMP TABLE g AS SELECT row_number() OVER () gid, match_id, team, hero_id,
        list_distinct("items.item_id") its FROM read_parquet('{(ROOT / "data/raw").as_posix()}/*.parquet') r WHERE {where};
      CREATE OR REPLACE TEMP TABLE b AS SELECT gid, hero_id, item_id FROM (SELECT gid, hero_id, unnest(its) item_id FROM g)
        WHERE item_id IN (SELECT item_id FROM shop);
      CREATE OR REPLACE TEMP TABLE e AS SELECT DISTINCT g.gid, g.hero_id, r.hero_id enemy_id FROM g
        JOIN read_parquet('{(ROOT / "data/raw").as_posix()}/*.parquet') r ON r.match_id = g.match_id AND r.team <> g.team;""")
    n = con.sql("SELECT count(*) FROM g").fetchall()[0][0]
    d = con.sql("""
      WITH nh AS (SELECT hero_id, count(*) n FROM g GROUP BY 1),
           rate AS (SELECT hero_id, item_id, count(*) / any_value(nh.n) p FROM b JOIN nh USING (hero_id) GROUP BY 1, 2),
           ex AS (SELECT enemy_id, item_id, sum(c * p) expected
                  FROM (SELECT hero_id, enemy_id, count(*) c FROM e GROUP BY 1, 2) JOIN rate USING (hero_id) GROUP BY 1, 2),
           ob AS (SELECT enemy_id, item_id, count(*) buys FROM e JOIN b USING (gid) GROUP BY 1, 2)
      SELECT enemy_id, item_id, expected, coalesce(buys, 0) buys FROM ex LEFT JOIN ob USING (enemy_id, item_id)""").df()
    d["ll"] = np.log((d.buys + K) / (d.expected + K))
    return d, n


def main() -> None:
    con = duckdb.connect()
    ids = [x["account_id"] for x in json.loads((ROOT / "data/pro/ranks.json").read_text()) if x["rank"] in (10, 11)]
    con.register("acc_df", pd.DataFrame({"a": ids}))
    con.register("shop", pd.read_csv(ROOT / "data/tags/items.csv")[["item_id"]])
    pl, n1 = lifts(con, "account_id IN (SELECT a FROM acc_df)")
    ma, n2 = lifts(con, "average_badge >= 100")
    lo, n3 = lifts(con, "average_badge >= 100 AND account_id NOT IN (SELECT a FROM acc_df)")
    print(f"her hráče: Ascendant/Eternus {n1:,}; zápasy s průměrem Ascendant+ {n2:,}; z nich ostatní hráči {n3:,}")
    cm = pd.read_csv(ROOT / "reports/counter_matrix.csv").rename(columns={"hero_id": "enemy_id"})
    d = cm.merge(pl, on=["item_id", "enemy_id"]).merge(ma[["item_id", "enemy_id", "ll"]], on=["item_id", "enemy_id"],
                                                       suffixes=("_players", "_matches"))
    api = pd.read_parquet(ROOT / "data/pro/pro_counters_matches.parquet")
    api["w"] = api.m_vs * api.rate_all + 1e-9
    api["x"] = np.log(api.lift) * api.w
    a = api.groupby(["item_id", "enemy_id"])[["x", "w"]].sum()
    d = d.merge((a.x / a.w).rename("ll_api").reset_index(), on=["item_id", "enemy_id"])
    d = d[d.expected >= 20]
    cols = {"players": "ll_players", "matches_local": "ll_matches", "matches_api": "ll_api"}

    def corr(x: pd.DataFrame) -> dict:
        w = (1 / x.se_pb ** 2).to_numpy()
        return {k: wcorr(x[c].to_numpy(), x.delta_pb.to_numpy(), w) for k, c in cols.items()}

    rng = np.random.default_rng(0)
    groups = [g for _, g in d.groupby("item_id")]
    bs = pd.DataFrame([corr(pd.concat([groups[i] for i in rng.integers(0, len(groups), len(groups))]))
                       for _ in range(500)])
    point = corr(d)
    rows = [{"metric": k, "corr": v, "lo": bs[k].quantile(.025), "hi": bs[k].quantile(.975)} for k, v in point.items()]
    for o in ("matches_local", "matches_api"):
        x = bs.players - bs[o]
        rows.append({"metric": f"players - {o}", "corr": point["players"] - point[o],
                     "lo": x.quantile(.025), "hi": x.quantile(.975)})
    out = pd.DataFrame(rows)
    out.to_csv(ROOT / "reports/pro_players_check.csv", index=False)
    print(f"{len(d):,} dvojic předmět × nepřítel")
    print(out.round(3).to_string(index=False))
    print("korelace liftů mezi vzorky:\n", d[list(cols.values())].corr().round(2).to_string())


if __name__ == "__main__":
    main()
