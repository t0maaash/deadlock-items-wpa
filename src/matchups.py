"""Soupeři a osobní zkušenost ve skóre předmětů (PLAN_MATCHUP.md).

terms() dává ke každému předmětu: team = vliv nepřátel v týmu (i soupeřů z linky), lane = vliv soupeřů na lince přes souly
(jen nákupy do 9. minuty), personal = vlastní výsledky s předmětem u hrdiny, silně smrštěné. Vše v pravděpodobnosti výhry.
Podklady: scripts/build_matchups.py, scripts/personal_model.py (data/postgame, jen na tomto počítači).
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
PERS_K = 1000            # her s předmětem, při kterých má vlastní výsledek poloviční váhu (změřeno na hráčích s ≥4 hrami za hrdinu)
LANES = (1, 4, 6)


@dataclass
class Matchups:
    team: dict[tuple[int, int], float] = field(default_factory=dict)     # (předmět, nepřítel) -> pravděpodobnost
    lane: dict[tuple[int, int], float] = field(default_factory=dict)     # (předmět, soupeř na lince) -> souly
    per_soul: float = 0.0
    lane_until: int = 540
    personal: dict[tuple[int, int], tuple[float, int]] = field(default_factory=dict)   # (hrdina, předmět) -> (součet, her)
    me: dict = field(default_factory=dict)                               # celé data/postgame/personal.json


def load(base: pathlib.Path = ROOT) -> Matchups:
    f, meta = base / "data/models/matchups.parquet", base / "data/models/matchups_meta.json"
    mu = Matchups()
    if f.exists() and meta.exists():
        d = pd.read_parquet(f)
        for kind in ("team", "lane"):
            g = d[d.kind == kind]
            setattr(mu, kind, dict(zip(zip(g.item_id.astype(int), g.enemy_id.astype(int)), g.b.astype(float))))
        m = json.loads(meta.read_text(encoding="utf-8"))
        mu.per_soul, mu.lane_until = m["per_soul"], m["lane_until"]
    p = ROOT / "data/postgame/personal.json"
    if p.exists():
        try:
            mu.me = json.loads(p.read_text(encoding="utf-8"))
            mu.personal = {(int(h), int(i)): (v[0], v[1]) for h, d in mu.me["items"].items() for i, v in d.items()}
        except (ValueError, KeyError, TypeError):   # poškozený soubor nesmí zastavit poradce
            mu.me, mu.personal = {}, {}
    return mu


def lane_enemies(players: list[dict], me: int) -> list[int]:
    """Hrdinové soupeřů na stejné lince; prázdné, když linka není známá."""
    mine = next(p for p in players if p["account_id"] == me)
    if mine.get("lane") not in LANES:
        return []
    return [p["hero_id"] for p in players if p["team"] != mine["team"] and p.get("lane") == mine["lane"]]


def terms(mu: Matchups, hero: int, enemies: list[int], lane: list[int], items: list[int]) -> pd.DataFrame:
    n = len(items)
    t = np.array([[mu.team.get((i, e), 0.0) for e in enemies] for i in items]).reshape(n, len(enemies))
    s = np.array([[mu.lane.get((i, e), 0.0) for e in lane] for i in items]).reshape(n, len(lane))
    out = pd.DataFrame(index=items)
    out["team"] = t.sum(1)
    out["vs_top"] = [enemies[k] for k in t.argmax(1)] if enemies and n else -1
    out["vs_top_b"] = t.max(1) if enemies and n else 0.0
    out["lane_souls"] = s.sum(1)
    out["lane"] = out.lane_souls * mu.per_soul
    out["personal"] = [mu.personal.get((hero, i), (0.0, 0))[0] / (mu.personal.get((hero, i), (0.0, 0))[1] + PERS_K) for i in items]
    return out
