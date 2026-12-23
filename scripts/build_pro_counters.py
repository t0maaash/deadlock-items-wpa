"""Co kupují hráči nejvyšších ranků proti konkrétním nepřátelským hrdinům (deadlock-api analytics).

--source players: jen nákupy hráčů, kteří sami mají jeden ze dvou nejvyšších ranků (Ascendant, Eternus;
aktuální rank z `/v1/players/rank`). Kandidáti = všichni hráči ze zápasů s průměrným rankem ≥ Archon od začátku
okna (`/v1/analytics/scoreboards/players`). Seznam se ukládá do data/pro/ranks.json a obnovuje po 7 dnech.
API bere nejvýš 1000 účtů na dotaz, proto se dotazy dělí po 1000 a sčítají. Kvůli hodinovému limitu API to trvá
~10 h (průběh se ukládá), proto to není výchozí a denní přepočet to nepoužívá.
Ukládá se zvlášť do data/models/pro_counters_players.parquet a poradce tato data upřednostní, dokud platí okno.
--source matches (výchozí, ~5 min): všechny nákupy v zápasech s průměrným rankem ≥ --min-badge. 84 % z nich jsou
stejně nákupy hráčů Ascendant/Eternus a signál je stejně silný (scripts/pro_api_compare.py).

Pro každého hrdinu H a nepřítele E se stáhne `/v1/analytics/item-stats` (hero_id=H, enemy_hero_ids=E)
od začátku aktuálního okna (data/pipeline_state.json).
Počty zápasů H a H proti E dává `/v1/analytics/hero-stats` a `/v1/analytics/hero-counter-stats`
(same_lane_filter=false, tedy nepřítel kdekoli na mapě).

    míra(I | H)     = zápasy H, kdy koupil I / zápasy H
    míra(I | H, E)  = totéž jen v zápasech, kde E hrál za nepřátele
    lift            = (koupě_HE + K · míra(I|H)) / (zápasy_HE + K) / míra(I|H)   (smrštěno k 1)

lift 1,5 = top hráči s hrdinou H kupují I proti E o 50 % častěji než obvykle.

    python scripts/build_pro_counters.py [--min-badge 100]

Výstup: data/models/pro_counters.parquet (pro poradce), reports/pro_counters_top.csv (přehled, v gitu)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
API = "https://api.deadlock-api.com/v1/analytics"
LIMIT_LOCK = threading.Lock()
K = 50          # pseudo-zápasy pro smrštění
MIN_RATE = 0.02  # předměty, které hrdina kupuje v < 2 % zápasů, se nehodnotí (lift by byl šum)


CACHE = ROOT / "data/pro/cache"
CACHE_DAYS = 2   # v otevřeném okně přibývají zápasy, starší odpovědi se stáhnou znovu


def get(path: str, params: dict, tries: int = 8) -> list[dict]:
    """GET s opakováním a mezipamětí na disku (navázání po přerušení; stejné parametry = stejný soubor).

    Při vyčerpání hodinového limitu IP (429 s next_request_in) počká, kolik API řekne; jinak 3, 6, 12 … max 60 s.
    """
    key = hashlib.sha1(f"{path}?{sorted(params.items())}".encode()).hexdigest()
    cf = CACHE / f"{key}.json"
    if cf.exists() and ("max_unix_timestamp" in params or time.time() - cf.stat().st_mtime < CACHE_DAYS * 86400):
        return json.loads(cf.read_text(encoding="utf-8"))
    last = None
    i = 0
    while i < tries:
        try:
            r = requests.get(f"{API}/{path}", params=params, timeout=90)
            if r.status_code == 200:
                CACHE.mkdir(parents=True, exist_ok=True)
                cf.write_text(r.text, encoding="utf-8")
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:120]}"
            if r.status_code == 429:
                try:
                    wait = float(r.json()["error"]["next_request_in"]) + 5
                except (ValueError, KeyError, TypeError):
                    wait = 60
                if wait > 60:
                    with LIMIT_LOCK:
                        print(f"  limit API vyčerpán, čekám {wait / 60:.0f} min", flush=True)
                time.sleep(wait)
                continue   # limit IP se nepočítá do pokusů: čekat, dokud API nepustí
            if r.status_code not in (408, 429, 500, 502, 503, 504):
                break
        except requests.RequestException as e:
            last = repr(e)
        time.sleep(min(60, 3 * 2 ** i))
        i += 1
    print(f"  {path} selhal: {last}", flush=True)
    raise RuntimeError(f"{path} hero={params.get('hero_id')} enemy={params.get('enemy_hero_ids')} selhalo: {last}")


TOP_RANKS = (10, 11)   # Ascendant, Eternus (/v1/assets/ranks)
RANKS_FILE = ROOT / "data/pro/ranks.json"


def top_players(window_start: int, max_age_days: float = 7) -> list[int]:
    """Účty s aktuálním rankem Ascendant/Eternus mezi hráči zápasů s průměrným rankem ≥ Archon."""
    if RANKS_FILE.exists() and time.time() - RANKS_FILE.stat().st_mtime < max_age_days * 86400:
        ranks = json.loads(RANKS_FILE.read_text(encoding="utf-8"))
    else:
        cand = get("scoreboards/players", {"sort_by": "matches", "min_average_badge": 80, "min_matches": 1,
                                            "min_unix_timestamp": window_start, "limit": 100000})
        ids = [c["account_id"] for c in cand]
        print(f"zjišťuji rank {len(ids):,} hráčů …", flush=True)
        ranks = []
        for i in range(0, len(ids), 100):
            r = requests.get("https://api.deadlock-api.com/v1/players/rank", timeout=60,
                             params={"account_ids": ",".join(map(str, ids[i:i + 100]))})
            if r.status_code == 200:
                ranks += [{"account_id": x["account_id"], "badge": x.get("badge"), "rank": x.get("rank")}
                          for x in r.json()]
        RANKS_FILE.parent.mkdir(parents=True, exist_ok=True)
        RANKS_FILE.write_text(json.dumps(ranks), encoding="utf-8")
    return sorted(x["account_id"] for x in ranks if x["rank"] in TOP_RANKS)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=("players", "matches"), default="matches")
    ap.add_argument("--min-badge", type=int, default=100, help="jen pro --source matches")
    ap.add_argument("--out", type=pathlib.Path, default=None,
                    help="výchozí data/models/pro_counters[_players].parquet")
    ap.add_argument("--state", type=pathlib.Path, default=ROOT / "data/pipeline_state.json", help="časové okno")
    args = ap.parse_args()
    args.out = args.out or ROOT / f"data/models/pro_counters{'_players' if args.source == 'players' else ''}.parquet"
    live = args.out.resolve() == (ROOT / "data/models/pro_counters.parquet").resolve()
    st = json.loads(args.state.read_text(encoding="utf-8"))
    base = {"min_unix_timestamp": st["window_start"]}
    if st.get("window_end"):
        base["max_unix_timestamp"] = st["window_end"]
    if args.source == "players":
        acc = top_players(st["window_start"])
        groups = [{**base, "account_ids": ",".join(map(str, acc[i:i + 1000]))} for i in range(0, len(acc), 1000)]
        who = f"{len(acc):,} hráčů s rankem Ascendant/Eternus"
    else:
        groups = [{**base, "min_average_badge": args.min_badge}]
        who = f"zápasy s průměrným rankem ≥ {args.min_badge}"

    heroes: dict[int, int] = {}
    vs: dict[tuple[int, int], int] = {}
    for g in groups:
        for h in get("hero-stats", g):
            heroes[h["hero_id"]] = heroes.get(h["hero_id"], 0) + h["matches"]
        for c in get("hero-counter-stats", {**g, "same_lane_filter": "false"}):
            k = (c["hero_id"], c["enemy_hero_id"])
            vs[k] = vs.get(k, 0) + c["matches_played"]
    jobs = [(h, None) for h in heroes] + [(h, e) for h in heroes for e in heroes if e != h and vs.get((h, e), 0) > 0]
    jobs = [(h, e, gi) for h, e in jobs for gi in range(len(groups))]
    print(f"{who}: {sum(heroes.values()):,} zápasů hráče; {len(jobs)} dotazů", flush=True)

    def fetch(job):
        h, e, gi = job
        # min_matches=1: výchozí 20 by vynechal méně časté předměty a ty by vypadaly jako „nikdy nekoupené“
        p = {**groups[gi], "hero_id": h, "same_lane_filter": "false", "min_matches": 1}
        if e is not None:
            p["enemy_hero_ids"] = str(e)
        return h, e, get("item-stats", p)

    t0 = time.time()
    rows = []
    with ThreadPoolExecutor(3) as ex:
        for i, (h, e, items) in enumerate(ex.map(fetch, jobs)):
            for it in items:
                rows.append({"hero_id": h, "enemy_id": -1 if e is None else e, "item_id": it["item_id"],
                             "buys": it["matches"], "wins": it["wins"]})
            if (i + 1) % 1000 == 0:
                print(f"  {i + 1}/{len(jobs)} ({time.time() - t0:.0f} s)", flush=True)
    df = pd.DataFrame(rows).groupby(["hero_id", "enemy_id", "item_id"], as_index=False)[["buys", "wins"]].sum()
    base_df = df[df.enemy_id == -1].drop(columns="enemy_id").rename(columns={"buys": "buys_all", "wins": "wins_all"})
    base_df["m_all"] = base_df.hero_id.map(heroes)
    base_df["rate_all"] = base_df.buys_all / base_df.m_all
    e = df[df.enemy_id != -1].merge(base_df, on=["hero_id", "item_id"])
    e["m_vs"] = [vs.get((h, x), 0) for h, x in zip(e.hero_id, e.enemy_id)]
    e["rate_vs"] = e.buys / e.m_vs
    e["lift"] = (e.buys + K * e.rate_all) / (e.m_vs + K) / e.rate_all
    # předměty, které proti E nikdo nekoupil, chybí v odpovědi -> doplnit nulou (lift < 1)
    full = base_df.merge(pd.DataFrame([{"hero_id": h, "enemy_id": x, "m_vs": m} for (h, x), m in vs.items()
                                       if h in heroes and x in heroes]), on="hero_id")
    full = full.merge(e[["hero_id", "enemy_id", "item_id", "buys", "wins"]], on=["hero_id", "enemy_id", "item_id"],
                      how="left").fillna({"buys": 0, "wins": 0})
    full["rate_vs"] = full.buys / full.m_vs
    full["lift"] = (full.buys + K * full.rate_all) / (full.m_vs + K) / full.rate_all
    full = full[full.rate_all >= MIN_RATE]
    out = args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    full.to_parquet(out)
    meta = {"source": args.source, "min_badge": args.min_badge if args.source == "matches" else None,
            "n_players": len(acc) if args.source == "players" else None,
            "player_games": int(sum(heroes.values())),
            "window_start": st["window_start"], "window_title": st["window_title"],
            "n_rows": int(len(full)), "pro_matches": int(sum(heroes.values()) // 12), "fetched_at": int(time.time())}
    out.with_name(out.stem + "_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")

    names = requests.get("https://api.deadlock-api.com/v1/assets/heroes", timeout=60).json()
    hn = {h["id"]: h["name"] for h in names}
    items = pd.read_csv(ROOT / "data/tags/items.csv").set_index("item_id").name
    top = full[(full.m_vs >= 200) & (full.buys >= 30)].copy()
    top["hero"], top["enemy"], top["item"] = top.hero_id.map(hn), top.enemy_id.map(hn), top.item_id.map(items)
    top = top.dropna(subset=["item"]).sort_values("lift", ascending=False)
    if live:
        top.groupby("hero").head(5)[["hero", "enemy", "item", "m_vs", "buys", "rate_all", "rate_vs", "lift"]] \
       .sort_values(["hero", "lift"], ascending=[True, False]).to_csv(ROOT / "reports/pro_counters_top.csv", index=False)
    print(f"hotovo za {time.time() - t0:.0f} s: {len(full):,} řádků (hrdina × nepřítel × předmět) -> {out}")
    print(f"rozdělení lift: {np.percentile(full.lift, [1, 10, 50, 90, 99]).round(2)}")
    print(top.head(15)[["hero", "enemy", "item", "m_vs", "rate_all", "rate_vs", "lift"]].to_string(index=False))


if __name__ == "__main__":
    main()
