"""Plánovač buildu: pořadí nákupů s nejvyšším součtem očekávaného přínosu za souly, které hráč bude mít (PLAN_MATCHUP.md, bod 3).

Přínos nákupu = hodnota předmětu u hrdiny ve fázi hry, kdy na něj budou souly (scripts/build_plan_data.py), + `extra` (vliv
soupeřů, osobní zkušenost, situace; dodá src/advisor.py). Omezení: souly podle času, počet míst, sleva a uvolněné místo za
vlastněnou součástku, jen předměty, které s hrdinou lidé kupují, a srážka za předměty, které spolu lidé nekupují.
Hledání: pro každou utracenou částku (po 800 soulech) se drží BEAM nejlepších rozpracovaných buildů.
"""
from __future__ import annotations

import pathlib
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
STEP = 800
SLOT = ("weapon", "spirit", "vitality")
BEAM = 40
MIN_SHARE = {1: 0.05, 2: 0.05, 3: 0.05, 4: 0.03}
PAIR_W = 0.025           # srážka na jednotku ln(lift) pod nulou: lift −0,22 ≈ −0,5 pb
CALIB = 0.13             # odhad zisku: lidé blíž plánu vyhrávali o 4,5–6 pb za celou shodu (neviděné zápasy), běžná shoda je 0,33–0,40
SLOTS_T, SLOTS_N = (0, 600, 1200, 1800), (4, 7, 10, 12)   # kolik předmětů hráči v daný čas drží (95. percentil)
MIX_FREE = 2400          # soulů navíc nad strop typu (na začátku hry poměry skáčou)
SPEND = 0.95             # část net worth, kterou hráč opravdu utratí


@dataclass
class Data:
    values: pd.DataFrame
    pairs: pd.DataFrame
    ref: pd.DataFrame
    pace: pd.DataFrame
    mix: pd.DataFrame        # hero_id, slot, cap: podíl útraty v typu, přes který jde jen pětina her hrdiny
    cache: dict = field(default_factory=dict)


def load(base: pathlib.Path = ROOT) -> Data | None:
    f = [base / f"data/models/build_{n}.parquet" for n in ("values", "pairs", "ref", "pace", "mix")]
    return Data(*(pd.read_parquet(x) for x in f)) if all(x.exists() for x in f) else None


def load_parts() -> dict[int, set[int]]:
    import advisor
    return advisor.load_parts()


def pace_of(d: Data, hero: int) -> tuple[np.ndarray, np.ndarray]:
    """(čas, net worth) obvyklý u hrdiny."""
    g = d.pace[d.pace.hero_id == hero]
    g = g if len(g) else d.pace.groupby("t", as_index=False).nw.median()
    return np.r_[0.0, g.t.to_numpy(float)], np.r_[0.0, np.maximum.accumulate(g.nw.to_numpy(float))]


def _hero(d: Data, items: pd.DataFrame, parts: dict[int, set[int]], hero: int, keep: tuple[int, ...]) -> dict:
    """Matice hrdiny; `keep` = vlastněné předměty, které musí být v seznamu, i když je s hrdinou skoro nikdo nekupuje."""
    key = (hero, keep)
    if key in d.cache:
        return d.cache[key]
    v = d.values[(d.values.hero_id == hero) & d.values.item_id.isin(items.index)]
    ok = v.drop_duplicates("item_id").set_index("item_id")
    ids = [int(i) for i, r in ok.iterrows() if r.share >= MIN_SHARE[int(r.tier)]]
    usable = set(ids)
    ids += [i for i in keep if i not in usable and i in items.index]
    pos = {i: k for k, i in enumerate(ids)}
    n = len(ids)
    val = np.zeros((4, n))
    val[:] = -0.01                                      # ve fázi, kdy ho s hrdinou nikdo nekupuje
    for r in v[v.item_id.isin(pos) & (v.n >= 50)].itertuples():
        val[r.ph, pos[r.item_id]] = r.v
    pair = np.zeros((n, n))
    p = d.pairs[(d.pairs.hero_id == hero) & d.pairs.i.isin(pos) & d.pairs.j.isin(pos)]
    pair[p.i.map(pos), p.j.map(pos)] = p.l
    part = np.zeros((n, n), bool)                       # part[i, j]: j je součástka i
    for i in ids:
        for j in parts.get(i, ()):
            if j in pos:
                part[pos[i], pos[j]] = True
    cost = items.loc[ids].cost.to_numpy(int)
    slot = np.array([[items.at[i, 'slot'] == s for i in ids] for s in SLOT]).reshape(3, n)
    m = d.mix[d.mix.hero_id == hero].set_index('slot').cap
    d.cache[key] = dict(slot=slot * cost, cap=np.array([m.get(s, 1.0) for s in SLOT]), sl=slot.argmax(0), ids=np.array(ids), val=val, pair=pair, part=part, cost=cost,
                        usable=np.array([i in usable for i in ids]))
    if len(d.cache) > 60:
        d.cache.pop(next(iter(d.cache)))
    return d.cache[key]


def plan(d: Data, items: pd.DataFrame, parts: dict[int, set[int]], hero: int, pace: tuple[np.ndarray, np.ndarray],
         extra: dict[int, float] | None = None, early: dict[int, float] | None = None, early_until: float = 540,
         owned: list[int] | None = None, t0: float = 0.0, nw0: float | None = None, until: float = 2100) -> dict | None:
    """`extra`: přičte se k hodnotě předmětu vždy, `early`: jen u nákupů před `early_until` (linka).
    `owned`, `t0`, `nw0`: pokračování rozehrané hry; tempo se posune na skutečný net worth."""
    own = tuple(sorted({int(i) for i in owned or () if i in items.index}))
    h = _hero(d, items, parts, hero, own)
    ids, cost = h["ids"], h["cost"]
    n = len(ids)
    if not n:
        return None
    ex = np.array([(extra or {}).get(int(i), 0.0) for i in ids])
    el = np.array([(early or {}).get(int(i), 0.0) for i in ids])
    until = max(until, t0 + 600)
    tt = np.arange(0, until + 1, 30.0)
    nw = np.interp(tt, *pace)
    if nw0 is not None:
        nw = np.maximum(nw + nw0 - np.interp(t0, *pace), nw0)
    nw = np.maximum.accumulate(nw)
    start_own = np.isin(ids, own)
    spent0 = int(cost[start_own].sum())
    money = np.maximum(SPEND * nw, spent0)
    budget = float(money[-1])

    def when(spent: np.ndarray) -> np.ndarray:
        return np.maximum(t0, tt[np.minimum(np.searchsorted(money, spent), len(tt) - 1)])

    beams: dict[int, list] = {spent0: [(0.0, start_own, start_own.copy(), ())]}   # spent -> (hodnota, držím, už koupeno, kroky)
    done: list = []
    for spent in range(spent0, int(budget) + 1, 100):
        states = beams.pop(spent, None)
        if not states:
            continue
        best: dict[bytes, tuple] = {}
        for s in states:
            k = s[1].tobytes()
            if k not in best or best[k][0] < s[0]:
                best[k] = s
        states = sorted(best.values(), key=lambda s: -s[0])[:BEAM]
        done.append((spent, states[0]))
        for v0, have, bought, steps in states:
            disc = (h["part"] & have) @ cost
            total = spent + cost - disc
            free = ~bought & h["usable"] & (total <= budget)
            free &= ~(h["part"][have].any(0) if have.any() else np.zeros(n, bool))   # součástka něčeho, co už mám
            t = when(total)
            slots = have.sum() + 1 - (h["part"] & have).sum(1)
            free &= slots <= np.maximum(np.interp(t, SLOTS_T, SLOTS_N), have.sum())
            # útrata v typu po nákupu nesmí být vyšší, než s hrdinou lidé hrají
            free &= (h["slot"] @ have)[h["sl"]] + total - spent <= h["cap"][h["sl"]] * total + MIX_FREE
            idx = np.flatnonzero(free)
            if not len(idx):
                continue
            ph = np.minimum(t[idx] // 600, 3).astype(int)
            other = have & (cost >= 2 * STEP)
            pen = PAIR_W * np.minimum(h["pair"][idx][:, other].mean(1), 0) if other.any() else 0.0
            gain = h["val"][ph, idx] + ex[idx] + el[idx] * (t[idx] < early_until) + pen
            order = np.argsort(-gain)[:30]
            for k in order:
                i = idx[k]
                hv = have & ~h["part"][i]
                hv[i] = True
                bt = bought.copy()
                bt[i] = True
                beams.setdefault(int(total[i]), []).append(
                    (v0 + float(gain[k]), hv, bt, (*steps, (int(i), int(total[i] - spent), float(t[i]), float(gain[k])))))
    if not done:
        return None
    # rozpočet se má využít: nejlepší z buildů, které utratí skoro vše
    top = max(s for s, _ in done)
    spent, best = max((x for x in done if x[0] >= top - 2 * STEP), key=lambda x: x[1][0] + 0.002 * (x[0] - top) / STEP)
    held, ups = start_own.copy(), []
    for i, *_ in best[3]:                                # co se při nákupu opravdu spotřebuje
        ups.append([items.at[int(ids[j]), "name"] for j in np.flatnonzero(h["part"][i] & held)])
        held &= ~h["part"][i]
        held[i] = True
    steps = [{"item_id": int(ids[i]), "name": items.at[int(ids[i]), "name"], "slot": items.at[int(ids[i]), "slot"],
              "tier": int(items.at[int(ids[i]), "tier"]), "cost": int(items.at[int(ids[i]), "cost"]), "pay": pay, "t": int(t),
              "value_pb": round(100 * g, 2), "extra_pb": round(100 * float(ex[i] + el[i] * (t < early_until)), 2),
              "upgrades": up}
             for (i, pay, t, g), up in zip(best[3], ups)]
    return {"steps": steps, "spent": int(spent), "budget": int(budget), "until": int(until),
            "value_pb": round(100 * best[0], 2), "gain_pb": _gain(d, hero, spent0, spent, best[0], ex, h)}


def _gain(d: Data, hero: int, spent0: int, spent: int, value: float, ex: np.ndarray, h: dict) -> float | None:
    """Odhad rozdílu proti obvyklému buildu hrdiny za stejné souly, zmenšený podle toho, jak se rozdíly potvrzují (CALIB)."""
    r = d.ref[d.ref.hero_id == hero].sort_values("level")
    if not len(r):
        return None
    lv, v = np.r_[0, r.level.to_numpy() * STEP], np.r_[0.0, r.v.to_numpy()]
    usual = float(np.interp(spent, lv, v) - np.interp(spent0, lv, v))
    return round(100 * CALIB * (value - usual), 1)
