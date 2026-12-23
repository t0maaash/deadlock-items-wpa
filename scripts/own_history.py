"""Najde vlastní starší zápasy ve veřejném data lake (podklad pro osobní model, scripts/personal_model.py).

Číslo účtu nikam neposílá: stáhne se celý sloupec account_id každého souboru a filtruje se až tady. Prohledané soubory si
pamatuje, další spuštění projde jen nové. Vše zůstává v data/postgame/history (mimo git).

    python scripts/own_history.py [--since 2026-09-01]

Výstup: data/postgame/history/<soubor>.parquet – všech 12 hráčů nalezených zápasů (hrdina, tým, linka, nákupy, výsledek).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pyarrow.parquet as pq

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import gamelog  # noqa: E402
import lake  # noqa: E402

OUT = ROOT / "data/postgame/history"
COLS = ('match_id, start_time, duration_s, game_mode, match_mode, account_id, team, hero_id, assigned_lane, won, net_worth, '
        'kills, deaths, assists, "items.game_time_s", "items.item_id", "items.sold_time_s", "stats.time_stamp_s", "stats.net_worth", "stats.kills"')


def out_path(f: dict) -> pathlib.Path:
    return OUT / (f["key"].split("match_player/")[1].replace("/", "_").rsplit(".", 1)[0] + ".parquet")


def incomplete(f: pathlib.Path) -> bool:
    """Soubor z verze bez průběhu soulů: stáhne se znovu."""
    return f.exists() and "stats.net_worth" not in pq.read_schema(f).names


def scan(f: dict, me: int) -> int:
    """Uloží zápasy hráče z jednoho souboru, vrací jejich počet."""
    con = lake.connect(2)
    con.execute("SET memory_limit='700MB'")
    try:
        con.execute(f"CREATE VIEW m AS SELECT * FROM read_vortex('{lake.file_url(f)}')")
        ids = [r[0] for r in con.execute(f"SELECT DISTINCT match_id FROM m WHERE account_id = {me}").fetchall()]
        if ids:
            out = out_path(f)
            con.execute(f"""COPY (SELECT {COLS} FROM m WHERE match_id IN ({', '.join(map(str, ids))})
                            QUALIFY row_number() OVER (PARTITION BY match_id, account_id ORDER BY created_at DESC) = 1)
                            TO '{out.as_posix()}'""")
        return len(ids)
    finally:
        con.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-09-01")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    done_f = OUT / "done.json"
    done = set(json.loads(done_f.read_text(encoding="utf-8"))) if done_f.exists() else set()
    since = dt.datetime.fromisoformat(args.since).replace(tzinfo=dt.timezone.utc).timestamp()
    files = [f for f in lake.table_files("match_player") if f["kind"] == "base" and (f.get("max_start_time") or 0) >= since
             and (f["key"] not in done or incomplete(out_path(f)))]
    files.sort(key=lambda f: -f["max_start_time"])
    me, n, bad, t0 = gamelog.account_id(), 0, 0, time.time()
    print(f"souborů k prohledání: {len(files)}", flush=True)

    def one(f: dict) -> tuple[dict, int | None]:
        for i in range(3):
            try:
                return f, scan(f, me)
            except Exception as e:  # noqa: BLE001 – výpadek sítě u jednoho souboru nesmí zahodit zbytek
                err = e
                time.sleep(5 * (i + 1))
        print(f"  {f['key']}: {str(err)[:150]}", flush=True)
        return f, None
    with ThreadPoolExecutor(args.workers) as ex:
        for i, (f, k) in enumerate(ex.map(one, files), 1):
            if k is None:
                bad += 1
            else:
                n += k
                done.add(f["key"])
            if i % 40 == 0 or i == len(files):
                done_f.write_text(json.dumps(sorted(done)), encoding="utf-8")
                print(f"[{time.time() - t0:.0f} s] {i}/{len(files)}, nalezeno zápasů: {n}", flush=True)
    print(f"hotovo, chyb: {bad}")


if __name__ == "__main__":
    main()
