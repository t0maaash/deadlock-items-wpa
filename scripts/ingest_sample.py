"""Stáhne vzorek zápasů z datového jezera do lokálního parquetu (jen sloupce potřebné pro WPA).

Příklad:
    python scripts/ingest_sample.py --since 2026-11-30T15:24:00Z --files 2 --out data/sample.parquet
"""
from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import lake  # noqa: E402

COLUMNS = [
    "match_id", "start_time", "duration_s", "match_mode", "game_mode", "match_outcome",
    "winning_team", "average_badge_team0", "average_badge_team1", "average_badge",
    "low_pri_pool", "new_player_pool", "not_scored",
    "account_id", "player_slot", "team", "hero_id", "assigned_lane", "party",
    "kills", "deaths", "assists", "net_worth", "player_level", "abandon_match_time_s", "won",
    "player_rank_initial_display_rank",
    '"objectives.destroyed_time_s"', '"objectives.team_objective"', '"objectives.team"',
    '"mid_boss.team_killed"', '"mid_boss.team_claimed"', '"mid_boss.destroyed_time_s"',
    '"death_details.game_time_s"', '"death_details.death_duration_s"',
    '"items.game_time_s"', '"items.item_id"', '"items.upgrade_id"', '"items.sold_time_s"', '"items.flags"',
    '"stats.time_stamp_s"', '"stats.net_worth"', '"stats.kills"', '"stats.deaths"', '"stats.assists"',
    '"stats.level"', '"stats.player_damage"', '"stats.player_damage_taken"', '"stats.creep_kills"',
    '"stats.neutral_kills"', '"stats.ability_points"',
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True, help="ISO čas UTC, např. 2026-11-30T15:24:00Z")
    ap.add_argument("--files", type=int, default=2, help="kolik nejnovějších base souborů použít")
    ap.add_argument("--every", type=int, default=0,
                    help="místo nejnovějších --files vezmi každý N-tý soubor přes celé období (rovnoměrně v čase)")
    ap.add_argument("--out", default="data/sample.parquet",
                    help="výstupní soubor; s --every adresář, kam se uloží jeden parquet na zdrojový soubor")
    args = ap.parse_args()

    since = int(dt.datetime.fromisoformat(args.since.replace("Z", "+00:00")).timestamp())
    files = [f for f in lake.table_files("match_player") if f["kind"] == "base" and f["max_start_time"] >= since]
    print(f"base souborů od {args.since}: {len(files)}; řádků celkem: {sum(f['rows'] for f in files):,}")
    if args.every:
        files.sort(key=lambda f: f["min_start_time"])
        files = files[:: args.every]
        outs = [pathlib.Path(args.out) / (pathlib.Path(f["key"]).parent.name + "_" + pathlib.Path(f["key"]).name)
                for f in files]
    else:
        files.sort(key=lambda f: f["max_start_time"], reverse=True)
        files = files[: args.files]
        outs = [pathlib.Path(args.out)]

    con = lake.connect()
    t0 = time.time()
    groups = [(files, outs[0])] if not args.every else [([f], o) for f, o in zip(files, outs)]
    for i, (fs, out) in enumerate(groups, 1):
        if out.exists():
            print(f"[{i}/{len(groups)}] {out.name} už existuje, přeskakuji")
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        lake.create_views(con, fs)
        tmp = out.with_suffix(".tmp")
        # Duplicitní řádky (match_id, account_id) -> nejnovější created_at.
        con.execute(
            f"""
            COPY (
                SELECT {', '.join(COLUMNS)}
                FROM match_player
                WHERE game_mode = 'Normal'
                  AND match_mode IN ('Ranked', 'Unranked')
                  AND match_outcome = 'TeamWin'
                  AND epoch(start_time) >= {since}
                QUALIFY row_number() OVER (PARTITION BY match_id, account_id ORDER BY created_at DESC) = 1
            ) TO '{tmp.as_posix()}' (FORMAT parquet, COMPRESSION zstd)
            """
        )
        tmp.replace(out)
        print(f"[{i}/{len(groups)}] {out.name} ({time.time() - t0:.0f} s)")
    pattern = (pathlib.Path(args.out) / "*.parquet").as_posix() if args.every else outs[0].as_posix()
    n = con.execute(f"SELECT count(*), count(DISTINCT match_id) FROM '{pattern}'").fetchall()[0]
    print(f"hotovo za {time.time() - t0:.0f} s: {n[0]:,} řádků (hráčů), {n[1]:,} zápasů -> {pattern}")


if __name__ == "__main__":
    main()
