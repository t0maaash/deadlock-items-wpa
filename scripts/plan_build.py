"""Build proti zadaným soupeřům mimo hru (záložka Můj build). Výstup JSON na stdout.

    python scripts/plan_build.py --hero 7 --team 1,13,17 --lane 13
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import advisor  # noqa: E402


def ids(s: str) -> list[int]:
    return [int(x) for x in s.split(",") if x]


def run(hero: int, team: list[int], lane: list[int]) -> dict:
    a = advisor.load_light()
    known = set(a.heroes.index)
    if hero not in known or not set(team) <= known or not set(lane) <= set(team) or len(team) > 6 or len(lane) > 2:
        raise ValueError("neznámý hrdina nebo soupeři")
    p = advisor.match_plan(a, hero, team, lane)
    if p is None:
        raise ValueError("chybí podklady plánovače (scripts/build_plan_data.py)")
    foes = a.mu.me.get("foes", {})
    p["games"], p["hero_games"] = a.mu.me.get("games", 0), a.mu.me.get("heroes", {}).get(str(hero), [0, 0])
    p["record"] = [{"hero": a.heroes.at[e, "name"], "lane": e in lane, "all": foes.get(str(e), [0, 0, 0, 0])} for e in team]
    return p


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--hero", type=int, required=True)
    ap.add_argument("--team", type=ids, default=[])
    ap.add_argument("--lane", type=ids, default=[])
    x = ap.parse_args()
    print(json.dumps(run(x.hero, x.team, x.lane), default=float))
