"""Rozbor dohraného zápasu (fáze B z PLAN_POSTGAME.md): z metadat zápasu udělá přehled rozhodnutí hráče.

analyze(assets, ref, data, me) → dict (jde uložit jako JSON):
- buys: každý nákup se skóre poradce ve chvíli nákupu – pořadí v tieru, ztráta proti nejlepší volbě, důvody,
- timing: klíčové předměty proti obvyklému času u stejného hrdiny,
- curve, deaths: průběh šance na výhru a smrti,
- damage: kdo mi dal kolik poškození a jakého typu, a jestli jsem proti tomu měl předmět,
- bench: souly, smrti, farma a neutracené souly proti hráčům stejného hrdiny.

Stav hry se skládá stejně jako trénovací data: net worth interpolovaný mezi snímky, K/D/A, level a poškození
z posledního snímku, předměty v ruce přesně podle času nákupu a prodeje. Ztráta je odhad z průměru mnoha zápasů.
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass

import numpy as np
import pandas as pd

import advisor

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAME_PB = 1.0      # menší rozdíl nebrat jako chybu
WEAK_PB = 2.0      # od téhle ztráty je nákup „slabý“
DMG_GROUPS = {"Bullet": "bullet", "Ability": "spirit", "UnknownAbility": "spirit", "Melee": "melee", "Misc": "other"}


@dataclass
class Ref:
    timing: pd.DataFrame     # index (hero_id, item_id): n, q
    bench: pd.DataFrame      # index (hero_id, ts): kvantily metrik
    quality: dict | None


QS = np.array([0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95])


def load_ref() -> Ref:
    d = ROOT / "data/models"
    q = d / "postgame_quality.json"
    return Ref(pd.read_parquet(d / "postgame_timing.parquet").set_index(["hero_id", "item_id"]).sort_index(),
               pd.read_parquet(d / "postgame_bench.parquet").set_index(["hero_id", "ts"]).sort_index(),
               json.loads(q.read_text(encoding="utf-8")) if q.exists() else None)


def pct(value: float, q: np.ndarray, probs: np.ndarray = QS) -> int:
    """Přibližný percentil hodnoty v rozložení zadaném kvantily (mimo krajní kvantily se ořízne)."""
    q = np.maximum.accumulate(np.asarray(q, float))
    same = np.flatnonzero(q == value)
    if len(same):   # shodné hodnoty (např. smrti): střed úseku, který zabírají
        return round(100 * float(probs[same[0]] + probs[same[-1]]) / 2)
    return round(100 * float(np.interp(value, q, probs)))


class Match:
    """Metadata zápasu převedená na stav 12 hráčů v libovolném čase."""

    def __init__(self, data: dict, known_items: set[int]):
        i = data["match_info"]
        self.info, self.duration = i, i["duration_s"]
        self.players = {p["account_id"]: p for p in i["players"]}
        self.slot = {p["player_slot"]: p for p in i["players"]}
        self.snap, self.items = {}, {}
        for acc, p in self.players.items():
            st = p["stats"]
            self.snap[acc] = {"ts": np.r_[0, [s["time_stamp_s"] for s in st]].astype(float)} | {
                k: np.r_[0, [s.get(k) or 0 for s in st]].astype(float)
                for k in ("net_worth", "kills", "deaths", "assists", "level", "player_damage", "creep_kills",
                          "neutral_kills", "player_damage_taken")}
            self.items[acc] = sorted(((x["game_time_s"], x["sold_time_s"], x["item_id"]) for x in p["items"]
                                      if x["item_id"] in known_items and x["game_time_s"] > 0))
        self.deaths = sorted((d["game_time_s"], p["account_id"], d["killer_player_slot"], d["death_duration_s"])
                             for p in i["players"] for d in p.get("death_details") or [])

    def at(self, acc: int, key: str, t: float) -> float:
        s = self.snap[acc]
        return float(s[key][np.searchsorted(s["ts"], t, side="right") - 1])

    def net_worth(self, acc: int, t: float) -> float:
        s = self.snap[acc]
        return float(np.interp(t, s["ts"], s["net_worth"]))

    def owned(self, acc: int, t: float) -> list[int]:
        return [i for b, sold, i in self.items[acc] if b <= t and (sold == 0 or sold > t)]

    def state(self, t: float) -> tuple[list[dict], dict[int, float]]:
        players = [{"account_id": acc, "team": 2 + p["team"], "hero_id": p["hero_id"],
                    "lane": p.get("assigned_lane"),
                    "net_worth": self.net_worth(acc, t), "kills": self.at(acc, "kills", t),
                    "deaths": self.at(acc, "deaths", t), "assists": self.at(acc, "assists", t),
                    "level": self.at(acc, "level", t), "hero_damage": self.at(acc, "player_damage", t),
                    "items": self.owned(acc, t)} for acc, p in self.players.items()]
        return players, {acc: self.at(acc, "player_damage", t - 300) if t >= 300 else 0.0 for acc in self.players}

    def win_prob(self, a: advisor.Assets, team: int, t: float) -> float:
        nw, k = [0.0, 0.0], [0, 0]   # [náš tým, soupeř]
        for acc, p in self.players.items():
            nw[p["team"] != team] += self.net_worth(acc, t)
        for d, acc, *_ in self.deaths:
            if d <= t:
                k[self.players[acc]["team"] == team] += 1
        return advisor.live_wp(a, t, nw[0], nw[1], k[0], k[1])


def analyze_buys(a: advisor.Assets, m: Match, me: int) -> list[dict]:
    out = []
    mine = m.items[me]
    for n, (t, sold, item) in enumerate(mine):
        players, dmg = m.state(t - 1)
        cand, ctx = advisor.score_candidates(a, players, me, t - 1, dmg)
        if item not in cand.index:   # opakovaný nákup předmětu, který už mám, nebo tier mimo 1–4
            continue
        row = cand.loc[item]
        g = cand[cand.tier == row.tier].sort_values("combo", ascending=False)
        me_p = next(p for p in players if p["account_id"] == me)
        # předmět zmizel ve chvíli, kdy jsem koupil jeho vylepšení
        into = next((i for b, _, i in mine[n + 1:] if sold and abs(b - sold) <= 1 and item in a.parts.get(i, ())), None)

        def desc(i: int) -> dict:
            r = g.loc[i]
            return {"item_id": int(i), "name": r["name"], "slot": r.slot, "score": round(100 * float(r.combo_rel), 2),
                    "why": advisor.reasons(r, ctx, me_p, a)}
        out.append({**desc(item), "t": int(t), "sold": int(sold), "tier": int(row.tier), "cost": int(row.cost),
                    "into": a.items.at[into, "name"] if into else None,
                    "rank": int((g.combo > row.combo).sum()) + 1, "n": len(g),
                    "gap": round(100 * float(g.combo.iloc[0] - row.combo), 2),
                    "better": [desc(i) for i in g.index[:3] if i != item and g.combo[i] > row.combo],
                    "diff": {str(i): round(100 * float(v - row.combo), 2) for i, v in g.combo.items() if i != item}})
    return out


def pick(buys: list[dict], n: int = 3) -> tuple[list[int], list[int]]:
    """Indexy nejlepších a nejslabších rozhodnutí. Součástka koupená kvůli vylepšení se za slabou nepočítá."""
    good = sorted((i for i, b in enumerate(buys) if b["rank"] <= 3 or b["gap"] < SAME_PB),
                  key=lambda i: -buys[i]["score"])[:n]
    weak = sorted((i for i, b in enumerate(buys) if b["gap"] >= WEAK_PB and b["rank"] > 3 and not b["into"]),
                  key=lambda i: -buys[i]["gap"])[:n]
    return good, weak


def analyze_timing(ref: Ref, hero: int, buys: list[dict]) -> list[dict]:
    out, seen = [], set()
    for b in buys:
        if b["tier"] < 3 or b["item_id"] in seen or (hero, b["item_id"]) not in ref.timing.index:
            continue
        seen.add(b["item_id"])
        r = ref.timing.loc[(hero, b["item_id"])]
        out.append({"name": b["name"], "t": b["t"], "median": int(r.q[3]), "pct": pct(b["t"], r.q), "n": int(r.n)})
    return out


def analyze_damage(a: advisor.Assets, m: Match, me: int) -> dict:
    dm = m.info.get("damage_matrix") or {}
    src = dm.get("source_details") or {}
    names, types = src.get("source_name", []), src.get("stat_type", [])
    my_slot = m.players[me]["player_slot"]
    by: dict[int, dict[str, float]] = {}
    for dealer in dm.get("damage_dealers", []):
        p = m.slot.get(dealer["dealer_player_slot"])
        if p is None or p["team"] == m.players[me]["team"]:
            continue
        for s in dealer.get("damage_sources", []):
            k = s["source_details_index"]
            if types[k] != 0 or names[k] not in DMG_GROUPS:
                continue
            for tgt in s.get("damage_to_players", []):
                if tgt["target_player_slot"] == my_slot and tgt.get("damage"):
                    d = by.setdefault(p["account_id"], {})
                    g = DMG_GROUPS[names[k]]
                    d[g] = d.get(g, 0) + tgt["damage"][-1]
    kills: dict[int, int] = {}
    for _, acc, killer, _ in m.deaths:
        if acc == me and killer in m.slot:
            kid = m.slot[killer]["account_id"]
            kills[kid] = kills.get(kid, 0) + 1
    total = sum(sum(d.values()) for d in by.values()) or 1
    rows = [{"hero_id": m.players[acc]["hero_id"], "hero": hero_name(a, m.players[acc]["hero_id"]),
             "damage": round(sum(d.values())), "share": round(sum(d.values()) / total, 3), "kills": kills.get(acc, 0),
             "bullet": round(d.get("bullet", 0) / (sum(d.values()) or 1), 2),
             "spirit": round(d.get("spirit", 0) / (sum(d.values()) or 1), 2)} for acc, d in by.items()]
    typ = {g: round(sum(d.get(g, 0) for d in by.values()) / total, 3) for g in ("bullet", "spirit", "melee", "other")}
    defence = {}
    for g, tag in (("bullet", "bullet_resist"), ("spirit", "spirit_resist")):
        got = [(t, i) for t, _, i in m.items[me] if a.items.at[i, tag]]
        defence[g] = [{"name": a.items.at[i, "name"], "t": int(t)} for t, i in got]
    return {"total": round(total), "types": typ, "defence": defence, "enemies": sorted(rows, key=lambda r: -r["damage"])}


def hero_name(a: advisor.Assets, h: int) -> str:
    return str(a.heroes.at[h, "name"]) if h in a.heroes.index else str(h)


def analyze_bench(a: advisor.Assets, ref: Ref, m: Match, me: int) -> list[dict]:
    hero, out = m.players[me]["hero_id"], []
    for t in m.snap[me]["ts"]:
        if (hero, int(t)) not in ref.bench.index:
            continue
        r = ref.bench.loc[(hero, int(t))]
        vals = {k: m.at(me, k, t) for k in ("net_worth", "deaths", "kills", "creep_kills", "neutral_kills",
                                            "player_damage", "player_damage_taken")}
        vals["unspent"] = vals["net_worth"] - sum(int(a.items.at[i, "cost"]) for i in m.owned(me, t))
        out.append({"t": int(t), "n": int(r.n)} | {k: {"v": round(v), "median": round(float(r[k][3])), "pct": pct(v, r[k])}
                                                   for k, v in vals.items()})
    return out


def mmss(t: float) -> str:
    return f"{int(t) // 60}:{int(t) % 60:02d}"


def takeaways(r: dict) -> list[str]:
    """Nejvýš 4 věty, co si z hry odnést. Jen to, co z čísel výrazně vyčnívá."""
    out = []
    if r["weak"]:
        b = r["buys"][r["weak"][0]]
        alt = " nebo ".join(x["name"] for x in b["better"][:2])
        out.append(f"Nejslabší nákup byl {b['name']} v {mmss(b['t'])}. Lépe vycházel {alt}.")
    strong = {b["name"] for b in r["buys"] if b["rank"] <= 5}
    late = [x for x in r["timing"] if x["pct"] >= 75 and x["name"] in strong]
    if late:
        x = max(late, key=lambda x: x["t"] - x["median"])
        out.append(f"{x['name']} byl dobrá volba, ale pozdě: v {mmss(x['t'])}, obvykle kolem {mmss(x['median'])}.")
    unspent = [b for b in r["bench"] if b["t"] >= 540 and b["unspent"]["pct"] >= 85]
    if unspent:
        b = max(unspent, key=lambda b: (b["unspent"]["pct"], -b["t"]))
        out.append(f"V {b['t'] // 60}. minutě zůstávalo hodně neutracených soulů: {num(b['unspent']['v'])}, "
                   f"obvykle {num(b['unspent']['median'])}.")
    d = r["damage"]
    kind = max(("bullet", "spirit"), key=lambda g: d["types"][g])
    if d["types"][kind] >= 0.55:
        first = min((x["t"] for x in d["defence"][kind]), default=None)
        if first is None or first > 1500:
            out.append(f"{d['types'][kind]:.0%} poškození proti vám bylo typu {kind}, ".replace("%", " %")
                       + ("ale žádný předmět proti němu jste za celou hru nekoupili." if first is None
                          else f"ale první obrana přišla až v {mmss(first)}."))
    if r["bench"]:
        b = r["bench"][-1]
        if b["deaths"]["pct"] >= 85:
            out.append(f"Víc smrtí než obvykle: {b['deaths']['v']} v {b['t'] // 60}. minutě, "
                       f"obvykle {b['deaths']['median']}. To může vážit víc než nákupy.")
        if b["net_worth"]["pct"] <= 20:
            out.append(f"Málo soulů: {num(b['net_worth']['v'])} v {b['t'] // 60}. minutě, "
                       f"obvykle {num(b['net_worth']['median'])}. To může vážit víc než nákupy.")
    return out[:4]


def num(x: float) -> str:
    return f"{round(x):,}".replace(",", " ")


def analyze(a: advisor.Assets, ref: Ref, data: dict, me: int) -> dict:
    m = Match(data, set(a.items.index))
    p, i = m.players[me], m.info
    buys = analyze_buys(a, m, me)
    good, weak = pick(buys)
    counted = [b for b in buys if not b["into"]]
    curve = [{"t": t, "wp": round(m.win_prob(a, p["team"], t), 3)}
             for t in [*range(60, m.duration, 60), m.duration - 1]]
    deaths = []
    for t, acc, killer, dur in m.deaths:
        if acc == me:
            k = m.slot.get(killer)
            deaths.append({"t": t, "dur": dur, "killer": hero_name(a, k["hero_id"]) if k else None,
                           "wp_before": round(m.win_prob(a, p["team"], max(t - 1, 1)), 3),
                           "wp_after": round(m.win_prob(a, p["team"], min(t + 60, m.duration - 1)), 3)})
    gaps = [b["gap"] for b in buys]
    quality = {"n": len(buys), "gap": round(float(np.mean(gaps)), 2) if gaps else None,
               "top3": round(float(np.mean([b["rank"] <= 3 for b in buys])), 2) if gaps else None,
               "n_weak": sum(b["gap"] >= WEAK_PB and b["rank"] > 3 for b in counted)}
    if gaps and len(gaps) >= 8 and ref.quality:   # kolik procent hráčů mělo ztrátu větší
        same_hero = ref.quality["hero_gap"].get(str(p["hero_id"]))
        quality["better_than"] = 100 - pct(quality["gap"], same_hero or ref.quality["gap"], np.array(ref.quality["q"]))
        quality["vs_hero"] = same_hero is not None
    out = {"match_id": i["match_id"], "start_time": i["start_time"], "duration_s": m.duration,
            "hero_id": p["hero_id"], "hero": hero_name(a, p["hero_id"]), "won": p["team"] == i["winning_team"],
            "kda": [p["kills"], p["deaths"], p["assists"]], "net_worth": p["net_worth"],
            "enemies": [hero_name(a, q["hero_id"]) for q in m.players.values() if q["team"] != p["team"]],
            "quality": quality, "buys": buys, "good": good, "weak": weak, "timing": analyze_timing(ref, p["hero_id"], buys),
            "curve": curve, "deaths": deaths, "damage": analyze_damage(a, m, me), "bench": analyze_bench(a, ref, m, me)}
    return out | {"takeaways": takeaways(out)}
