"""Spočítá stav hry (fáze 2.3) pro:
  1. každý nákup shop předmětu – stav těsně před nákupem (t − 1 s), z pohledu kupujícího,
  2. tréninkové vzorky pro model WP – v každém 5min okně zápasu jeden náhodný čas (jako Jalovaara 2024),
     z pohledu obou týmů (zrcadlení).

Vstupní soubory se zpracují každý zvlášť (zápas leží vždy celý v jednom souboru), takže paměť nezávisí
na celkovém objemu dat. Hotové části se při opakovaném spuštění přeskočí.

    python scripts/build_states.py "data/raw/*.parquet"      # nebo data/sample.parquet

Výstupy (jeden soubor na vstupní soubor):
    data/states/purchase/*.parquet, data/states/train/*.parquet, data/states/heroes/*.parquet
    data/work.duckdb – pomocné tabulky posledního zpracovaného souboru (pro validate_states.py)
"""
from __future__ import annotations

import glob
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import duckdb  # noqa: E402

import lake  # noqa: E402
import state  # noqa: E402

SEED = 42
OUT = pathlib.Path("data/states")


def train_times(con: duckdb.DuckDBPyConnection, seed: float) -> None:
    """Tabulka train_q: jeden náhodný čas v každém 5min okně zápasu, všechny sekundy zápasu stejně často.

    Čas za koncem zápasu se zahodí. Posunutí na poslední sekundu dávalo po 40. minutě 30 % stavů, ve kterých už je
    rozhodnuto, a model pak pozdní hře věřil víc, než měl.
    """
    con.execute(f"SELECT setseed({seed})")
    con.execute("""
    CREATE TABLE train_q AS
    SELECT row_number() OVER () AS qid, match_id, t FROM (
      SELECT m.match_id, m.duration_s, (w * 300 + floor(random() * 300))::INT AS t
      FROM matches m, range(0, 20) AS r(w)
    )
    WHERE t < duration_s
    """)


def build_chunk(src: str, name: str, seed: float) -> tuple[int, int, int]:
    db = pathlib.Path("data/work.duckdb")
    db.unlink(missing_ok=True)
    con = duckdb.connect(str(db))
    con.execute("SET memory_limit='8GB'; SET threads=6; SET temp_directory='data/duckdb_tmp'; "
                "SET preserve_insertion_order=false")
    con.execute("INSTALL httpfs; LOAD httpfs;")
    lake.create_views(con)
    con.execute("CREATE TABLE it AS SELECT id, name, type, item_slot_type slot, item_tier tier, cost FROM assets.items")
    state.load_match_tables(con, src)
    n_m = con.execute("SELECT count(*) FROM matches").fetchall()[0][0]

    paths = {k: OUT / k / f"{name}.parquet" for k in ("heroes", "purchase", "train")}
    tmp = {k: p.with_suffix(".tmp") for k, p in paths.items()}

    # hrdinové týmů (pro sílu hrdinů v modelu WP)
    con.execute(f"""
    COPY (SELECT r.match_id, r.team, r.hero_id, r.won::INT won FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id)
    TO '{tmp['heroes'].as_posix()}' (FORMAT parquet)
    """)

    # 1) nákupy
    con.execute("""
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
    ) TO '{tmp['purchase'].as_posix()}' (FORMAT parquet)
    """)

    # 2) tréninkové vzorky: jeden náhodný čas v každém 5min okně
    train_times(con, seed)
    state.state_at(con, "train_q", "train_state0")
    con.execute(f"""
    COPY (
      SELECT * FROM (SELECT {state.perspective_sql('train_state0', "'Team0'")}, 'Team0' AS team FROM train_state0 s)
      UNION ALL BY NAME
      SELECT * FROM (SELECT {state.perspective_sql('train_state0', "'Team1'")}, 'Team1' AS team FROM train_state0 s)
    ) TO '{tmp['train'].as_posix()}' (FORMAT parquet)
    """)
    n_p = con.execute(f"SELECT count(*) FROM read_parquet('{tmp['purchase'].as_posix()}')").fetchall()[0][0]
    n_t = con.execute(f"SELECT count(*) FROM read_parquet('{tmp['train'].as_posix()}')").fetchall()[0][0]
    con.close()
    for k in paths:   # až po úspěchu celé části
        tmp[k].replace(paths[k])
    return n_m, n_p, n_t


def main() -> None:
    pattern = sys.argv[1] if len(sys.argv) > 1 else "data/sample.parquet"
    files = sorted(glob.glob(pattern))
    if not files:
        sys.exit(f"žádné vstupní soubory pro {pattern}")
    for k in ("heroes", "purchase", "train"):
        (OUT / k).mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    tot = [0, 0, 0]
    for i, f in enumerate(files):
        name = pathlib.Path(f).stem
        if (OUT / "train" / f"{name}.parquet").exists():
            print(f"[{i + 1}/{len(files)}] {name}: hotovo dříve, přeskakuji")
            continue
        n = build_chunk(f, name, seed=(SEED + i) / 1000)
        tot = [a + b for a, b in zip(tot, n)]
        print(f"[{i + 1}/{len(files)}] {name}: {n[0]:,} zápasů, {n[1]:,} nákupů, {n[2]:,} tréninkových stavů "
              f"({time.time() - t0:.0f} s)", flush=True)
    print(f"hotovo za {time.time() - t0:.0f} s: nově {tot[0]:,} zápasů, {tot[1]:,} stavů nákupů, "
          f"{tot[2]:,} tréninkových stavů")


if __name__ == "__main__":
    main()
