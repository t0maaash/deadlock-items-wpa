"""Jádro živého poradce (fáze 4): ze stavu zápasu (12 hráčů z přenosu) spočítá doporučení předmětů.

Stav hráče (dict): account_id, team (2 = Amber/Team0, 3 = Sapphire/Team1), hero_id, net_worth, kills,
deaths, assists, level, hero_damage, items (seznam id shop předmětů v ruce).

Rysy kontextu odpovídají přesně tréninku (scripts/build_context.py + scripts/context_model.py:load):
podíly net worth, K/D/A, útrata po slotech a tagech, hrozby, tagy nepřátelských hrdinů. Poškození za
posledních ~5 min se počítá z historie stavů (`dmg_5min_ago`).

Pořadí kandidátů: combo = 0,48 × WPA po hrdinech + 1,05 × kontextový model (fáze 3)
                 + PRO_W × součet ln(lift) přes nepřátele (co top hráči s vaším hrdinou kupují proti nim),
uvnitř tieru. Lift je z nákupů hráčů Ascendant/Eternus, viz load_pro().
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, field

import joblib
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMBO_W = {"hero": 0.48, "ctx": 1.05}
# 1 pb za jednotku ln(lift) a nepřítele. Kalibrace (scripts/pro_check.py): mezi dvojicemi předmět × nepřítel
# odpovídá rozdílu ln(lift) 0,15 rozdíl WPA proti tomu nepříteli 0,13 pb, tj. ~0,9 pb na jednotku ln(lift).
# Účinky nepřátel se sčítají (každý nepřítel mění WPA zvlášť), proto součet, ne průměr.
PRO_W = 0.01
SLOTS = ("weapon", "spirit", "vitality")
EN_TAGS = ("sustain", "cc", "anti_heal", "anti_cc", "shred", "bullet_resist", "spirit_resist", "barrier", "invis")


@dataclass
class Assets:
    model: object
    ctx_cols: list[str]
    item_tags: tuple[str, ...]
    hero_codes: dict[int, int]
    items: pd.DataFrame          # index item_id: name, slot, tier, cost, tagy, code
    heroes: pd.DataFrame         # index hero_id: name, spirit_share, hard_cc, soft_cc, heal
    hero_wpa: dict[tuple[int, int], float]   # (hero_id, item_id) -> WPA v pravděpodobnosti
    global_wpa: dict[int, float]
    wp_model: object | None
    ctx_ref: dict[int, dict[str, float]]   # medián kontextu po 5min úsecích (scripts/build_live_models.py)
    pro: pd.DataFrame | None = None        # index (hero_id, enemy_id, item_id): lift, buys, m_vs
    pro_meta: dict | None = None
    parts: dict[int, set[int]] = field(default_factory=dict)   # předmět -> všechny jeho součástky (i nepřímé)


def load_pro(source: str = "auto") -> tuple[pd.DataFrame | None, dict | None]:
    """Volby top hráčů. auto = jen hráči Ascendant/Eternus, pokud jsou ze stejného nebo novějšího okna než rychlá
    data ze zápasů Ascendant+ (ta obnovuje denní přepočet); po updatu hry tedy rychlá data, dokud se hráči nestáhnou."""
    found = {}
    for src, stem in (("players", "pro_counters_players"), ("matches", "pro_counters")):
        f, mp = ROOT / f"data/models/{stem}.parquet", ROOT / f"data/models/{stem}_meta.json"
        if f.exists() and mp.exists() and source in ("auto", src):
            found[src] = (f, json.loads(mp.read_text(encoding="utf-8")))
    if not found:
        return None, None
    # při shodě okna vyhrává první, tj. hráči
    f, meta = max(found.values(), key=lambda v: v[1]["window_start"])
    return pd.read_parquet(f).set_index(["hero_id", "enemy_id", "item_id"]).sort_index(), meta


def load_parts() -> dict[int, set[int]]:
    f = ROOT / "data/tags/components.csv"
    direct: dict[int, set[int]] = {}
    if f.exists():
        for r in pd.read_csv(f).itertuples():
            direct.setdefault(int(r.item_id), set()).add(int(r.component_id))

    def walk(i: int) -> set[int]:
        return set().union(*({c} | walk(c) for c in direct.get(i, ())))
    return {i: walk(i) for i in direct}


def load_assets(base: pathlib.Path = ROOT) -> Assets:
    """`base`: odkud vzít modely a tagy (scripts/refresh_models.py zkouší nové ve vlastní složce)."""
    b = joblib.load(base / "data/models/context_hgb.joblib")
    items = b["items"].set_index("item_id")
    heroes = pd.read_csv(base / "data/tags/heroes.csv").set_index("hero_id")
    name_to_id = {n: i for i, n in items.name.items()}
    hw = pd.read_csv(ROOT / "reports/hero_wpa.csv")
    hero_wpa = {(int(r.hero_id), name_to_id[r.name]): r.wpa_shrunk / 100
                for r in hw.itertuples() if r.name in name_to_id}
    gw = pd.read_csv(ROOT / "reports/wpa_items.csv")
    global_wpa = {name_to_id[r.name]: r.wpa / 100 for r in gw.itertuples() if r.name in name_to_id}
    wp = base / "data/models/live_wp.joblib"
    ref_path = base / "data/models/ctx_reference.json"
    ref = {int(k): {c: (np.nan if v is None else v) for c, v in d.items()}
           for k, d in json.loads(ref_path.read_text(encoding="utf-8")).items()} if ref_path.exists() else {}
    pro, pro_meta = load_pro()
    return Assets(b["model"], list(b["ctx"]), tuple(b["item_tags"]), b["hero_codes"], items, heroes, hero_wpa,
                  global_wpa, joblib.load(wp) if wp.exists() else None, ref, pro, pro_meta, load_parts())


def pro_scores(a: Assets, hero: int, enemies: list[int], items: list[int]) -> pd.DataFrame:
    """Součet ln(lift) přes nepřátele + nepřítel s největším liftem (pro důvod). Chybějící = lift 1."""
    out = pd.DataFrame(index=items, data={"pro": 0.0, "pro_top_lift": 1.0, "pro_top_enemy": -1})
    if a.pro is None or hero not in a.pro.index.get_level_values(0):
        return out
    sub = a.pro.loc[hero]
    logs = np.zeros(len(items))
    best = np.ones(len(items))
    best_e = np.full(len(items), -1)
    pos = {i: k for k, i in enumerate(items)}
    for e in enemies:
        if e not in sub.index.get_level_values(0):
            continue
        s = sub.loc[e]
        s = s[s.index.isin(pos)]
        idx = np.array([pos[i] for i in s.index], dtype=int)
        lift = s.lift.to_numpy()
        logs[idx] += np.clip(np.log(lift), -1.0, 1.0)   # jeden nepřítel nesmí přebít ostatní
        better = lift > best[idx]
        best[idx[better]] = lift[better]
        best_e[idx[better]] = e
    out["pro"] = logs
    out["pro_top_lift"] = best
    out["pro_top_enemy"] = best_e
    return out


def live_wp(a: Assets, t: float, nw_own: float, nw_enemy: float, k_own: float, k_enemy: float) -> float:
    """Šance týmu na výhru z rysů dostupných v přenosu (scripts/build_live_models.py)."""
    if a.wp_model is None:
        return 0.5
    x = np.array([[t, nw_own, nw_enemy, k_own, k_enemy]], dtype=np.float32)
    return float(a.wp_model.predict_proba(x)[0, 1])


def _spend(a: Assets, items: list[int]) -> dict[str, float]:
    out = {s: 0.0 for s in SLOTS} | {t: 0.0 for t in EN_TAGS}
    for i in items:
        if i not in a.items.index:
            continue
        r = a.items.loc[i]
        out[r.slot] += r.cost
        for t in EN_TAGS:
            out[t] += r.cost * r[t]
    return out


def _div(x: float, y: float) -> float:
    return x / y if y else np.nan


def context(a: Assets, players: list[dict], me: int, t: float, dmg_5min_ago: dict[int, float],
            pre_wp: float | None = None) -> dict[str, float]:
    """Rysy kontextu z pohledu hráče `me` (account_id) v herním čase t [s]."""
    mine = next(p for p in players if p["account_id"] == me)
    allies = [p for p in players if p["team"] == mine["team"]]
    enemies = [p for p in players if p["team"] != mine["team"]]
    al_nw = sum(p["net_worth"] for p in allies)
    en_nw = sum(p["net_worth"] for p in enemies)
    sp = {p["account_id"]: _spend(a, p["items"]) for p in players}
    en_sp = {k: sum(sp[p["account_id"]][k] for p in enemies) for k in SLOTS + EN_TAGS}
    al_sp = {k: sum(sp[p["account_id"]][k] for p in allies) for k in SLOTS}
    my_sp = sp[me]
    en_tot = sum(en_sp[s] for s in SLOTS)
    al_tot = sum(al_sp[s] for s in SLOTS)
    my_tot = sum(my_sp[s] for s in SLOTS)
    top_nw = max(enemies, key=lambda p: p["net_worth"])
    top_k = max(enemies, key=lambda p: p["kills"])
    rec = {p["account_id"]: p["hero_damage"] - dmg_5min_ago.get(p["account_id"], 0.0) for p in enemies}
    top_dmg = max(enemies, key=lambda p: rec[p["account_id"]])
    h = a.heroes

    def ht(hero: int, col: str) -> float:
        return float(h.at[hero, col]) if hero in h.index else 0.0

    if pre_wp is None:
        pre_wp = live_wp(a, t, al_nw, en_nw, sum(p["kills"] for p in allies), sum(p["kills"] for p in enemies))
    c = {
        "t": t, "pre_wp": pre_wp,
        "nw_lead": _div(al_nw - en_nw, al_nw + en_nw),
        "my_nw_share": _div(mine["net_worth"], al_nw), "my_vs_top_nw": _div(mine["net_worth"], top_nw["net_worth"]),
        "my_k": mine["kills"], "my_d": mine["deaths"], "my_a": mine["assists"], "my_lvl": mine["level"],
        "my_weapon_share": _div(my_sp["weapon"], my_tot), "my_spirit_share": _div(my_sp["spirit"], my_tot),
        "n_owned": len([i for i in mine["items"] if i in a.items.index]),
        "top_nw_share": _div(top_nw["net_worth"], en_nw), "top_k": top_k["kills"],
        "top_dmg_share": _div(rec[top_dmg["account_id"]], sum(rec.values())),
        "en_weapon_share": _div(en_sp["weapon"], en_tot), "en_spirit_share": _div(en_sp["spirit"], en_tot),
        "en_vitality_share": _div(en_sp["vitality"], en_tot),
        "al_weapon_share": _div(al_sp["weapon"], al_tot), "al_spirit_share": _div(al_sp["spirit"], al_tot),
        "en_heal": sum(ht(p["hero_id"], "heal") for p in enemies),
        "en_hard_cc": sum(ht(p["hero_id"], "hard_cc") for p in enemies),
        "en_soft_cc": sum(ht(p["hero_id"], "soft_cc") for p in enemies),
        "en_hero_spirit": sum(ht(p["hero_id"], "spirit_share") for p in enemies) / 6,
        "top_nw_spirit": ht(top_nw["hero_id"], "spirit_share"), "top_nw_heal": ht(top_nw["hero_id"], "heal"),
        "top_nw_cc": ht(top_nw["hero_id"], "hard_cc"), "my_hero_spirit": ht(mine["hero_id"], "spirit_share"),
    }
    for tg in EN_TAGS:
        c[f"en_tg_{tg}_share"] = _div(en_sp[tg], en_tot)
    return c


def _features(a: Assets, ctx: dict[str, float], hero_id: int, item_ids: list[int]) -> np.ndarray:
    it = a.items.loc[item_ids]
    cvec = np.array([ctx[c] for c in a.ctx_cols], dtype=np.float32)
    hc = a.hero_codes.get(hero_id, np.nan)
    return np.column_stack([it["code"].to_numpy(), np.full(len(it), hc), it["tier"].to_numpy(), it["cost"].to_numpy(),
                            it[list(a.item_tags)].to_numpy(), np.tile(cvec, (len(it), 1))]).astype(np.float32)


def score_candidates(a: Assets, players: list[dict], me: int, t: float, dmg_5min_ago: dict[int, float],
                     tiers: tuple[int, ...] = (1, 2, 3, 4), pro_weight: float = PRO_W) -> tuple[pd.DataFrame, dict]:
    """Skóre všech předmětů, které jde koupit (nevlastněné a ne součástky vlastněných), a rysy kontextu."""
    mine = next(p for p in players if p["account_id"] == me)
    ctx = context(a, players, me, t, dmg_5min_ago)
    owned = set(mine["items"])
    owned |= set().union(*(a.parts.get(i, set()) for i in owned))
    cand = a.items[a.items.tier.isin(tiers) & ~a.items.index.isin(owned)].copy()
    cand["ctx"] = a.model.predict(_features(a, ctx, mine["hero_id"], list(cand.index)))
    # situační korekce: tentýž model v typické situaci ve stejné fázi hry (bez obecné síly předmětu)
    ref = a.ctx_ref.get(min(int(t // 300), max(a.ctx_ref, default=0)))
    if ref:
        ref = {**ref, "t": t}
        cand["sit"] = cand["ctx"] - a.model.predict(_features(a, ref, mine["hero_id"], list(cand.index)))
    else:
        cand["sit"] = 0.0
    cand["hero_wpa"] = [a.hero_wpa.get((mine["hero_id"], i), a.global_wpa.get(i, 0.0)) for i in cand.index]
    enemies = [p["hero_id"] for p in players if p["team"] != mine["team"]]
    cand = cand.join(pro_scores(a, mine["hero_id"], enemies, list(cand.index)))
    cand["pro_w"] = pro_weight * cand.pro
    cand["combo"] = COMBO_W["hero"] * cand.hero_wpa + COMBO_W["ctx"] * cand.ctx + cand.pro_w
    for col in ("combo", "ctx", "hero_wpa", "sit", "pro_w"):
        cand[f"{col}_rel"] = cand[col] - cand.groupby("tier")[col].transform("mean")
    return cand, ctx


def recommend(a: Assets, players: list[dict], me: int, t: float, dmg_5min_ago: dict[int, float],
              tiers: tuple[int, ...] = (1, 2, 3, 4), top_n: int = 6, pro_weight: float = PRO_W,
              build: dict | None = None) -> dict:
    """`build`: uložený build hrdiny (scripts/build_store.py); předměty z něj se označí a přidá se `build_plan`."""
    mine = next(p for p in players if p["account_id"] == me)
    cand, ctx = score_candidates(a, players, me, t, dmg_5min_ago, tiers, pro_weight)
    recs = {}
    in_build = set(build["versions"][-1]["items"]) if build else set()
    for tier, g in cand.groupby("tier"):
        top = g.sort_values("combo", ascending=False).head(top_n)
        recs[int(tier)] = [{"item_id": int(i), "name": r["name"], "slot": r.slot, "cost": int(r.cost),
                            "score_pb": round(100 * r.combo_rel, 2), "hero_pb": round(100 * r.hero_wpa_rel, 2),
                            "ctx_pb": round(100 * r.ctx_rel, 2), "sit_pb": round(100 * r.sit_rel, 2),
                            "pro_pb": round(100 * r.pro_w_rel, 2), "pro_lift": round(float(r.pro_top_lift), 2),
                            "pro_vs": a.heroes.name.get(int(r.pro_top_enemy), ""),
                            "in_build": int(i) in in_build, "why": reasons(r, ctx, mine, a)}
                           for i, r in top.iterrows()]
    return {"t": t, "me": me, "hero_id": mine["hero_id"], "win_prob": ctx["pre_wp"], "context": ctx,
            "pro_meta": a.pro_meta, "pro_weight": pro_weight,
            "build_plan": build_plan(a, cand, ctx, mine, build, t) if build else None, "recs": recs, "threats": threats(a, players, mine, dmg_5min_ago), "enemy_profile": enemy_profile(ctx)}


BUILD_SAME_PB = 1.0      # menší rozdíl skóre = stejně dobrá volba (stejná hranice jako v rozboru po zápase)
BUILD_LATE_S = 600       # předmět, který obvykle kupuji o víc než 10 min dřív, jsem nejspíš vynechal schválně


def build_plan(a: Assets, cand: pd.DataFrame, ctx: dict, mine: dict, build: dict, t: float, n: int = 4) -> list[dict]:
    """Další předměty z vlastního buildu podle obvyklého času a jejich skóre teď.

    Když v tieru vychází jiný předmět zřetelně lépe, `better` řekne který, o kolik a proč. `better.same_slot`: je stejného
    typu, tedy výměna, jakou by směl navrhnout i Můj build (src/builds.py); má přednost před předmětem jiného typu.
    """
    out = []
    items = build["versions"][-1]["items"]
    for i in sorted(items, key=lambda i: build["info"].get(str(i), {}).get("t", 0)):
        usual = build["info"].get(str(i), {}).get("t", 0)
        if i not in cand.index or usual < t - BUILD_LATE_S:   # už ho mám (nebo jeho vylepšení), nebo je po něm
            continue
        row = cand.loc[i]
        g = cand[(cand.tier == row.tier) & ~cand.index.isin(items)].sort_values("combo", ascending=False)
        g = g[100 * (g.combo - row.combo) >= BUILD_SAME_PB]
        better = None
        if len(g):
            same = g[g.slot == row.slot]
            j = (same if len(same) else g).index[0]
            b = g.loc[j]
            better = {"item_id": int(j), "name": b["name"], "slot": b.slot, "gap_pb": round(100 * float(b.combo - row.combo), 2),
                      "same_slot": bool(len(same)), "why": reasons(b, ctx, mine, a)}
        out.append({"item_id": int(i), "name": row["name"], "slot": row.slot, "tier": int(row.tier), "usual_t": int(usual),
                    "score_pb": round(100 * float(row.combo_rel), 2),
                    "rank": int((cand[cand.tier == row.tier].combo > row.combo).sum()) + 1, "better": better})
        if len(out) == n:
            break
    return out


def reasons(r: pd.Series, c: dict[str, float], mine: dict, a: Assets | None = None) -> list[str]:
    """Důvody ověřené ve fázi 3 (typ poškození → odolnost, tier-4 anti-heal v pozdní hře) + volba top hráčů."""
    out = []
    if a is not None and r.pro_top_lift >= 1.3 and r.pro_top_enemy in a.heroes.index:
        out.append(f"top hráči s {a.heroes.at[mine['hero_id'], 'name'] if mine['hero_id'] in a.heroes.index else 'tvým hrdinou'}"
                   f" to proti {a.heroes.at[r.pro_top_enemy, 'name']} kupují {r.pro_top_lift:.1f}× častěji")
    if r.bullet_resist and c["en_weapon_share"] >= 0.45:
        out.append(f"nepřátelé mají {c['en_weapon_share']:.0%} útraty ve weapon předmětech")
    if r.spirit_resist and c["en_spirit_share"] >= 0.45:
        out.append(f"nepřátelé mají {c['en_spirit_share']:.0%} útraty ve spirit předmětech")
    if r.anti_heal and r.tier >= 4 and c["t"] >= 1200 and c["en_tg_sustain_share"] >= 0.12:
        out.append(f"nepřátelé léčí: {c['en_tg_sustain_share']:.0%} jejich útraty je sustain")
    if abs(r.hero_wpa_rel) >= 0.003:
        out.append(f"u tvého hrdiny {100 * r.hero_wpa_rel:+.1f} pb proti průměru tieru")
    if abs(r.sit_rel) >= 0.003:
        out.append(f"situace v zápase {100 * r.sit_rel:+.1f} pb proti typickému zápasu")
    return out


def threats(a: Assets, players: list[dict], mine: dict, dmg_5min_ago: dict[int, float]) -> list[dict]:
    enemies = [p for p in players if p["team"] != mine["team"]]
    en_nw = sum(p["net_worth"] for p in enemies) or 1
    rec = {p["account_id"]: p["hero_damage"] - dmg_5min_ago.get(p["account_id"], 0.0) for p in enemies}
    tot = sum(rec.values()) or 1
    out = []
    for p in sorted(enemies, key=lambda p: -p["net_worth"]):
        h = a.heroes.loc[p["hero_id"]] if p["hero_id"] in a.heroes.index else None
        out.append({"hero_id": p["hero_id"], "hero": h["name"] if h is not None else str(p["hero_id"]),
                    "nw": p["net_worth"], "nw_share": p["net_worth"] / en_nw,
                    "kda": f"{p['kills']}/{p['deaths']}/{p['assists']}", "dmg_share_5min": rec[p["account_id"]] / tot,
                    "dmg_type": h["dmg_type"] if h is not None else "?",
                    "items": [a.items.at[i, "name"] for i in p["items"] if i in a.items.index]})
    return out


def enemy_profile(c: dict[str, float]) -> dict:
    return {"weapon": c["en_weapon_share"], "spirit": c["en_spirit_share"], "vitality": c["en_vitality_share"],
            "sustain": c["en_tg_sustain_share"], "cc_items": c["en_tg_cc_share"],
            "heal_abilities": c["en_heal"], "hard_cc_abilities": c["en_hard_cc"]}
