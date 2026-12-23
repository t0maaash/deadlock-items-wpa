"""Návrhy výměn v buildu (fáze D z PLAN_POSTGAME.md).

Pravidlo `suggest` je společné pro vlastní build i pro kontrolu na cizích hráčích (scripts/build_check.py), proto
pracuje s tabulkami pro libovolný počet dvojic hráč × hrdina (sloupec key):

- buys: key, game, item_id – koupené předměty tieru 2–4, které se potom nezměnily ve vylepšení,
- cand: key, game, item_id, alt, diff – o kolik pb měl předmět `alt` ve chvíli nákupu vyšší skóre než koupený.

Vyměňuje se jen v rámci stejného tieru a stejného typu (weapon / spirit / vitality). Skóre hodnotí předměty jednotlivě
a dává nahoru obranné; bez téhle podmínky by build postupně přišel o poškození.
"""
from __future__ import annotations

import pathlib

import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIN_GAMES = 5        # her s hrdinou
LAST_GAMES = 10      # starší hry se neberou
CORE = 0.6           # podíl her, ve kterých předmět koupím, aby patřil do základu
USUAL = 0.4          # tolik už stačí, aby se nenavrhoval jako novinka
MIN_DIFF = 1.0       # pb
MIN_WINS = 0.6       # v jakém podílu her musí náhrada vycházet lépe
MIN_PICK = 0.03      # náhradu musí s hrdinou kupovat aspoň 3 % hráčů
MAX_SWAPS = 2


def pick_rates() -> pd.DataFrame:
    """Jaký podíl hráčů hrdiny předmět za hru koupí (z tabulek pro rozbor po zápase)."""
    t = pd.read_parquet(ROOT / "data/models/postgame_timing.parquet")[["hero_id", "item_id", "n"]]
    b = pd.read_parquet(ROOT / "data/models/postgame_bench.parquet")
    t["rate"] = t.n / t.hero_id.map(b[b.ts == 900].set_index("hero_id").n)
    return t[["hero_id", "item_id", "rate"]]


def shares(buys: pd.DataFrame) -> pd.DataFrame:
    """Podíl her, ve kterých hráč předmět koupil: key, item_id, share, n (her celkem)."""
    n = buys.groupby("key").game.nunique().rename("n")
    s = buys.drop_duplicates(["key", "game", "item_id"]).groupby(["key", "item_id"]).size().rename("k").reset_index()
    s = s.join(n, on="key")
    s["share"] = s.k / s.n
    return s


def eligible(sh: pd.DataFrame, items: pd.DataFrame, pick: pd.DataFrame, parts: dict[int, set[int]],
             heroes: pd.Series, same_slot: bool = True) -> pd.DataFrame:
    """Přípustné výměny item_id → alt pro základní předměty. pick: hero_id, item_id, rate; heroes: key → hero_id."""
    core = sh[(sh.share >= CORE) & (sh.k >= 3)][["key", "item_id", "share"]].copy()
    core["hero_id"] = core.key.map(heroes)
    core["tier"], core["slot"] = core.item_id.map(items.tier), core.item_id.map(items.slot)
    alt = pick[pick.rate >= MIN_PICK][["hero_id", "item_id"]].rename(columns={"item_id": "alt"})
    alt["tier"], alt["alt_slot"] = alt.alt.map(items.tier), alt.alt.map(items.slot)
    e = core.merge(alt, on=["hero_id", "tier"])
    e = e[e.item_id != e.alt]
    if same_slot:
        e = e[e.slot == e.alt_slot]
    usual = sh[sh.share >= USUAL][["key", "item_id"]]
    rel = pd.DataFrame([(a, b) for a, bs in parts.items() for b in bs] + [(b, a) for a, bs in parts.items() for b in bs]
                       + [(i, i) for i in items.index], columns=["item_id", "alt"])
    # náhrada už v buildu je, nebo je součástkou / vylepšením něčeho, co v něm zůstává
    taken = usual.merge(rel, on="item_id").rename(columns={"item_id": "keep"})
    m = e.merge(taken, on=["key", "alt"], how="left")
    bad = m[m.keep.notna() & (m.keep != m.item_id)][["key", "item_id", "alt"]].drop_duplicates()
    e = e.merge(bad, on=["key", "item_id", "alt"], how="left", indicator=True)
    return e[e._merge == "left_only"].drop(columns=["_merge", "alt_slot"])


def suggest(cand: pd.DataFrame, elig: pd.DataFrame, max_swaps: int = MAX_SWAPS) -> pd.DataFrame:
    """Nejvýš max_swaps výměn na key: item_id, alt, diff (průměr), se, wins, n. Každý předmět jen jednou."""
    d = cand.merge(elig[["key", "item_id", "alt"]], on=["key", "item_id", "alt"])
    d["win"] = d["diff"] > 0
    g = d.groupby(["key", "item_id", "alt"]).agg(diff=("diff", "mean"), sd=("diff", "std"), n=("diff", "size"),
                                                 wins=("win", "mean")).reset_index()
    g["se"] = g.sd.fillna(0) / g.n ** 0.5
    g = g[(g.n >= 3) & (g["diff"] >= MIN_DIFF) & (g.wins >= MIN_WINS) & (g["diff"] > 2 * g.se)]
    out = []
    for _, s in g.sort_values("diff", ascending=False).groupby("key", sort=False):
        used: set[int] = set()
        for r in s.itertuples():
            if r.item_id not in used and r.alt not in used:
                out.append(r)
                used |= {r.item_id, r.alt}
                if len(used) == 2 * max_swaps:
                    break
    return pd.DataFrame(out).drop(columns=["Index", "sd"], errors="ignore") if out else g.drop(columns="sd")


# --- vlastní build z rozebraných zápasů ---
SHOW = 3             # od kolika her se build ukáže
REJECT_GAMES = 5     # odmítnutý návrh se smí vrátit až po tolika dalších hrách


def frames(games: list[dict]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Tabulky pro shares/suggest z rozborů jednoho hrdiny (key = 0)."""
    b, c = [], []
    for g, r in enumerate(games):
        seen = set()
        for x in r["buys"]:
            if x["tier"] < 2 or x["into"] or x["item_id"] in seen:
                continue
            seen.add(x["item_id"])
            b.append((0, g, x["item_id"]))
            c += [(0, g, x["item_id"], int(i), d) for i, d in x["diff"].items()]
    return (pd.DataFrame(b, columns=["key", "game", "item_id"]),
            pd.DataFrame(c, columns=["key", "game", "item_id", "alt", "diff"]))


def usual_items(games: list[dict]) -> tuple[list[int], dict[str, dict]]:
    """Předměty koupené aspoň v CORE her, seřazené podle obvyklého času, a údaje o nich."""
    seen: dict[int, list[dict]] = {}
    for r in games:
        for x in {x["item_id"]: x for x in reversed(r["buys"])}.values():   # první nákup v každé hře
            seen.setdefault(x["item_id"], []).append(x)
    info = {}
    for i, xs in seen.items():
        if len(xs) >= CORE * len(games):
            into = [x["into"] for x in xs if x["into"]]
            info[str(i)] = {"name": xs[0]["name"], "slot": xs[0]["slot"], "tier": xs[0]["tier"], "k": len(xs),
                            "t": int(pd.Series([x["t"] for x in xs]).median()),
                            "into": max(set(into), key=into.count) if 2 * len(into) > len(xs) else None}
    return sorted((int(i) for i in info), key=lambda i: info[str(i)]["t"]), info


def update_hero(old: dict | None, hero_id: int, games: list[dict], a, timing: pd.DataFrame,
                pick: pd.DataFrame, now: float, window: dict | None = None) -> dict | None:
    """Přepočte build a návrhy hrdiny. games: rozbory od nejstaršího, `diff` ohodnocený aktuálními daty.

    window: okno dat {start, title} z denní aktualizace. S novým patchem přestávají platit dřívější odmítnutí.
    """
    total, games = len(games), games[-LAST_GAMES:]
    if not games or (old is None and len(games) < SHOW):
        return old
    ids, info = usual_items(games)
    h = old or {"hero": games[-1]["hero"], "versions": [], "rejected": [], "suggestions": [], "info": {}}
    if len(h["versions"]) <= 1 and len(games) >= SHOW:   # dokud jste nic nezměnil, build sleduje vaše zvyky
        h["versions"] = [{"v": 1, "at": now, "items": ids, "note": f"z vašich {len(games)} her"}]
    h["info"] = h["info"] | info
    if window:
        if h.get("window", window)["start"] != window["start"]:
            h["rejected"] = []
        h["window"] = window
    h.update(n_games=len(games), total=total, need=MIN_GAMES, updated=now, suggestions=[])
    if len(games) < MIN_GAMES or not h["versions"]:
        return h
    current = set(h["versions"][-1]["items"])
    buys, cand = frames(games)
    sh = shares(buys)
    kept = pd.DataFrame([(0, i, USUAL, 0, len(games)) for i in current - set(ids)],
                        columns=["key", "item_id", "share", "k", "n"])   # přijaté, ale ještě ne obvyklé
    known = pd.concat([sh, kept], ignore_index=True) if len(kept) else sh
    e = eligible(known, a.items, pick, a.parts, pd.Series({0: hero_id}))
    e = e[e.item_id.isin(current) & ~e.alt.isin(current)]
    no = {(r["item"], r["alt"]) for r in h["rejected"] if total - r["games"] < REJECT_GAMES}
    e = e[pd.Series([(i, j) not in no for i, j in zip(e.item_id, e.alt)], index=e.index, dtype=bool)]
    for r in suggest(cand, e).itertuples():
        i, j = int(r.item_id), int(r.alt)
        t = int(timing.loc[(hero_id, j)].q[3]) if (hero_id, j) in timing.index else None
        x = a.items.loc[j]
        h["suggestions"].append({
            "item": i, "alt": j, "item_name": a.items.at[i, "name"], "alt_name": x["name"], "slot": x.slot,
            "tier": int(x.tier), "diff": round(float(r.diff), 2), "wins": round(r.wins * r.n), "n": int(r.n), "t": t,
            "alt_info": {"name": x["name"], "slot": x.slot, "tier": int(x.tier), "k": 0,
                         "t": h["info"][str(i)]["t"], "into": None}})
    return h
