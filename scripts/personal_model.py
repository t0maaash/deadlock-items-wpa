"""Osobní zkušenost pro skóre a plánovač: výsledky s předměty, bilance proti hrdinům a tempo soulů (PLAN_MATCHUP.md, bod 2).

Vlastní zápasy z data/postgame/history (scripts/own_history.py) a z rozborů po hře (data/postgame/raw). Vše zůstává jen tady.
U každého nákupu: výhra − šance na výhru těsně před ním − obvyklá hodnota předmětu u hrdiny. Součty se ve skóre smršťují
(src/matchups.py, PERS_K). Bilance proti hrdinům se jen ukazuje: v datech se u hráčů neopakuje, takže skóre nemění.

    python scripts/personal_model.py      # data/postgame/personal.json
"""
from __future__ import annotations

import gzip
import json
import pathlib
import sys
import time

import joblib
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import gamelog  # noqa: E402

POST = ROOT / "data/postgame"
GRID = list(range(0, 2701, 180))
PACE_GAMES = 5          # her s hrdinou, od kterých má vlastní tempo; jinak tempo ze všech her


def from_history() -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for f in sorted((POST / "history").glob("*.parquet")):
        if f.name.startswith("tmp_"):     # DuckDB ho právě zapisuje
            continue
        d = pd.read_parquet(f)
        if "stats.net_worth" not in d:
            continue
        for r in d[d.game_mode == "Normal"].to_dict("records"):
            out.setdefault(int(r["match_id"]), []).append({
                "acc": int(r["account_id"]), "team": int(r["team"] == "Team1"), "hero": int(r["hero_id"]), "lane": int(r["assigned_lane"] or 0),
                "won": bool(r["won"]), "ts": np.array(r["stats.time_stamp_s"], float), "nw": np.array(r["stats.net_worth"], float),
                "k": np.array(r["stats.kills"], float), "at": r["start_time"].timestamp(),
                "items": list(zip(r["items.game_time_s"], r["items.item_id"]))})
    return out


def from_raw() -> dict[int, list[dict]]:
    out = {}
    for f in (POST / "raw").glob("*.json.gz"):
        i = json.loads(gzip.decompress(f.read_bytes()))["match_info"]
        if i.get("game_mode") != 1:
            continue
        out[int(i["match_id"])] = [{
            "acc": p["account_id"], "team": p["team"], "hero": p["hero_id"], "lane": p.get("assigned_lane") or 0,
            "won": p["team"] == i["winning_team"], "ts": np.array([s["time_stamp_s"] for s in p["stats"]], float),
            "nw": np.array([s["net_worth"] for s in p["stats"]], float), "k": np.array([s.get("kills") or 0 for s in p["stats"]], float),
            "at": i["start_time"], "items": [(x["game_time_s"], x["item_id"]) for x in p["items"]]} for p in i["players"]]
    return out


def build(matches: dict[int, list[dict]], me: int, wp, tiers: dict[int, int], value: dict[tuple[int, int, int], float]) -> dict:
    items: dict[str, dict[str, list]] = {}
    foes: dict[str, list] = {}
    heroes: dict[str, list] = {}
    pace: dict[str, list] = {"all": []}
    n = 0
    for ps in sorted(matches.values(), key=lambda ps: ps[0]["at"]):
        mine = next((p for p in ps if p["acc"] == me), None)
        if mine is None or len(ps) != 12 or any(len(p["ts"]) == 0 for p in ps):
            continue
        n += 1
        h = heroes.setdefault(str(mine["hero"]), [0, 0])
        h[0] += 1
        h[1] += mine["won"]
        for p in ps:
            if p["team"] != mine["team"]:
                e = foes.setdefault(str(p["hero"]), [0, 0, 0, 0])   # her, výher, z toho na lince her, výher
                e[0] += 1
                e[1] += mine["won"]
                if p["lane"] and p["lane"] == mine["lane"]:
                    e[2] += 1
                    e[3] += mine["won"]
        end = mine["ts"][-1]
        nw = [float(np.interp(t, np.r_[0, mine["ts"]], np.r_[0, mine["nw"]])) if t <= end else None for t in GRID]
        pace.setdefault(str(mine["hero"]), []).append(nw)
        pace["all"].append(nw)
        first: dict[int, float] = {}
        for t, i in mine["items"]:
            if tiers.get(int(i), 9) <= 4 and t > 0:
                first[int(i)] = min(first.get(int(i), 1e9), float(t))
        if not first:
            continue
        t = np.array(list(first.values()))

        def total(team: int, key: str) -> np.ndarray:
            return sum(np.interp(t, np.r_[0, p["ts"]], np.r_[0, p[key]]) for p in ps if p["team"] == team)
        us, en = mine["team"], 1 - mine["team"]
        pre = wp.predict_proba(np.column_stack([t, total(us, "nw"), total(en, "nw"), total(us, "k"), total(en, "k")]).astype(np.float32))[:, 1]
        for i, tt, w in zip(first, t, pre):
            x = float(mine["won"]) - float(w) - value.get((mine["hero"], i, min(int(tt // 600), 3)), 0.0)
            s = items.setdefault(str(mine["hero"]), {}).setdefault(str(i), [0.0, 0, 0])
            s[0] += x
            s[1] += 1
            s[2] += int(mine["won"])

    def med(rows: list) -> list:
        out, last = [], 0.0
        for t, col in zip(GRID, zip(*rows)):
            v = [x for x in col if x is not None]
            if len(v) < 3 and t:      # tak dlouhých her je málo
                break
            last = max(last, float(np.median(v)))
            out.append([t, round(last)])
        return out
    return {"games": n, "items": items, "foes": foes, "heroes": heroes, "at": int(time.time()),
            "pace": {k: med(v[-30:]) for k, v in pace.items() if len(v) >= PACE_GAMES}}


def main() -> None:
    me = gamelog.account_id()
    matches = from_history() | from_raw()
    tags = pd.read_csv(ROOT / "data/tags/items.csv")
    v = pd.read_parquet(ROOT / "data/models/build_values.parquet")
    d = build(matches, me, joblib.load(ROOT / "data/models/live_wp.joblib"), dict(zip(tags.item_id, tags.tier)),
              dict(zip(zip(v.hero_id, v.item_id, v.ph), v.v)))
    if not d["games"]:
        print("žádné vlastní hry; poradce počítá jen s obecnými daty")
        return
    out = POST / "personal.json"
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(out)
    print(f"vlastních her: {d['games']}, hrdinů: {len(d['heroes'])}, tempo pro {len(d['pace']) - 1} hrdinů")


if __name__ == "__main__":
    main()
