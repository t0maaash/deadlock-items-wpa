"""Spočítá stav hry (fáze 2.3) pro:
  1. každý nákup shop předmětu – stav těsně před nákupem (t − 1 s), z pohledu kupujícího,
  2. tréninkové vzorky pro model WP – v každém 5min okně zápasu jeden náhodný čas (jako Jalovaara 2024),
     z pohledu obou týmů (zrcadlení).

    python scripts/build_states.py data/sample.parquet

Výstupy: data/work.duckdb (pomocné tabulky), data/purchase_states.parquet, data/train_states.parquet
"""
from __future__ import annotations

import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import duckdb  # noqa: E402

import lake  # noqa: E402
import state  # noqa: E402

SEED = 42


def main() -> None:
    sample = sys.argv[1] if len(sys.argv) > 1 else "data/sample.parquet"
    t0 = time.time()
    db = pathlib.Path("data/work.duckdb")
    db.unlink(missing_ok=True)
    con = duckdb.connect(str(db))
    con.execute("INSTALL httpfs; LOAD httpfs;")
    lake.create_views(con)
    con.execute("CREATE TABLE it AS SELECT id, name, type, item_slot_type slot, item_tier tier, cost FROM assets.items")

    state.load_match_tables(con, sample)
    print(f"tabulky událostí: {time.time() - t0:.0f} s; zápasů: {con.execute('SELECT count(*) FROM matches').fetchall()[0][0]:,}")

    # 1) nákupy
    con.execute(f"""
    CREATE TABLE purchases AS
    SELECT row_number() OVER () AS qid, r.match_id, r.account_id, r.team, r.hero_id,
           x[1]::INT AS t_buy, x[1]::INT - 1 AS t, x[2]::INT AS sold, x[4] AS flags,
           i.id AS item_id, i.name, i.tier, i.cost, i.slot
    FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id,
         unnest(list_zip(r."items.game_time_s", r."items.sold_time_s", r."items.item_id", r."items.flags")) AS u(x)
    JOIN it i ON i.id = x[3] AND i.type = 'upgrade'
    WHERE x[1] > 0
    """)
    state.state_at(con, "purchases", "purchase_state0")
    con.execute(f"""
    COPY (
      SELECT p.account_id, p.team, p.hero_id, p.t_buy, p.sold, p.flags, p.item_id, p.name, p.tier, p.cost, p.slot,
             {state.perspective_sql('purchase_state0', 'p.team')}
      FROM purchase_state0 s JOIN purchases p USING (qid)
    ) TO 'data/purchase_states.parquet' (FORMAT parquet)
    """)
    print(f"stavy nákupů: {time.time() - t0:.0f} s")

    # 2) tréninkové vzorky: jeden náhodný čas v každém 5min okně
    con.execute(f"SELECT setseed({SEED / 100})")
    con.execute("""
    CREATE TABLE train_q AS
    SELECT row_number() OVER () AS qid, match_id, t FROM (
      SELECT m.match_id,
             least(m.duration_s - 1, w * 300 + floor(random() * 300))::INT AS t
      FROM matches m, range(0, 20) AS r(w)
      WHERE w * 300 < m.duration_s
    )
    """)
    state.state_at(con, "train_q", "train_state0")
    con.execute(f"""
    COPY (
      SELECT * FROM (SELECT {state.perspective_sql('train_state0', "'Team0'")}, 'Team0' AS team FROM train_state0 s)
      UNION ALL BY NAME
      SELECT * FROM (SELECT {state.perspective_sql('train_state0', "'Team1'")}, 'Team1' AS team FROM train_state0 s)
    ) TO 'data/train_states.parquet' (FORMAT parquet)
    """)
    n_p = con.execute("SELECT count(*) FROM 'data/purchase_states.parquet'").fetchall()[0][0]
    n_t = con.execute("SELECT count(*) FROM 'data/train_states.parquet'").fetchall()[0][0]
    print(f"hotovo za {time.time() - t0:.0f} s: {n_p:,} stavů nákupů, {n_t:,} tréninkových stavů (obě perspektivy)")


if __name__ == "__main__":
    main()
