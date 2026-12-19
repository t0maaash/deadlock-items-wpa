"""Co kupují hráči nejvyšších ranků proti konkrétním nepřátelským hrdinům (deadlock-api analytics).

Pro každého hrdinu H a nepřítele E se stáhne `/v1/analytics/item-stats` (hero_id=H, enemy_hero_ids=E) ze zápasů
s průměrným rankem ≥ MIN_BADGE (Ascendant a Eternus) od začátku aktuálního okna (data/pipeline_state.json).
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
import json
import pathlib
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
API = "https://api.deadlock-api.com/v1/analytics"
K = 50          # pseudo-zápasy pro smrštění
MIN_RATE = 0.02  # předměty, které hrdina kupuje v < 2 % zápasů, se nehodnotí (lift by byl šum)


def get(path: str, params: dict, tries: int = 4) -> list[dict]:
    for i in range(tries):
        try:
            r = requests.get(f"{API}/{path}", params=params, timeout=90)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503):
                time.sleep(2 * (i + 1))
                continue
            r.raise_for_status()
        except requests.RequestException:
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{path} {params} selhalo")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-badge", type=int, default=100)
    args = ap.parse_args()
    st = json.loads((ROOT / "data/pipeline_state.json").read_text(encoding="utf-8"))
    base = {"min_average_badge": args.min_badge, "min_unix_timestamp": st["window_start"]}
    if st.get("window_end"):
        base["max_unix_timestamp"] = st["window_end"]

    heroes = {h["hero_id"]: h["matches"] for h in get("hero-stats", base)}
    vs = {(c["hero_id"], c["enemy_hero_id"]): c["matches_played"]
          for c in get("hero-counter-stats", {**base, "same_lane_filter": "false"})}
    jobs = [(h, None) for h in heroes] + [(h, e) for h in heroes for e in heroes if e != h and vs.get((h, e), 0) > 0]
    print(f"{len(heroes)} hrdinů, {sum(heroes.values()) // 12:,} zápasů s rankem ≥ {args.min_badge}; {len(jobs)} dotazů")

    def fetch(job):
        h, e = job
        # min_matches=1: výchozí 20 by vynechal méně časté předměty a ty by vypadaly jako „nikdy nekoupené“
        p = {**base, "hero_id": h, "same_lane_filter": "false", "min_matches": 1}
        if e is not None:
            p["enemy_hero_ids"] = str(e)
        return h, e, get("item-stats", p)

    t0 = time.time()
    rows = []
    with ThreadPoolExecutor(8) as ex:
        for i, (h, e, items) in enumerate(ex.map(fetch, jobs)):
            for it in items:
                rows.append({"hero_id": h, "enemy_id": -1 if e is None else e, "item_id": it["item_id"],
                             "buys": it["matches"], "wins": it["wins"]})
            if (i + 1) % 300 == 0:
                print(f"  {i + 1}/{len(jobs)} ({time.time() - t0:.0f} s)", flush=True)
    df = pd.DataFrame(rows)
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
    out = ROOT / "data/models/pro_counters.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    full.to_parquet(out)
    meta = {"min_badge": args.min_badge, "window_start": st["window_start"], "window_title": st["window_title"],
            "n_rows": int(len(full)), "pro_matches": int(sum(heroes.values()) // 12), "fetched_at": int(time.time())}
    (ROOT / "data/models/pro_counters_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")

    names = requests.get("https://api.deadlock-api.com/v1/assets/heroes", timeout=60).json()
    hn = {h["id"]: h["name"] for h in names}
    items = pd.read_csv(ROOT / "data/tags/items.csv").set_index("item_id").name
    top = full[(full.m_vs >= 200) & (full.buys >= 30)].copy()
    top["hero"], top["enemy"], top["item"] = top.hero_id.map(hn), top.enemy_id.map(hn), top.item_id.map(items)
    top = top.dropna(subset=["item"]).sort_values("lift", ascending=False)
    top.groupby("hero").head(5)[["hero", "enemy", "item", "m_vs", "buys", "rate_all", "rate_vs", "lift"]] \
       .sort_values(["hero", "lift"], ascending=[True, False]).to_csv(ROOT / "reports/pro_counters_top.csv", index=False)
    print(f"hotovo za {time.time() - t0:.0f} s: {len(full):,} řádků (hrdina × nepřítel × předmět) -> {out}")
    print(f"rozdělení lift: {np.percentile(full.lift, [1, 10, 50, 90, 99]).round(2)}")
    print(top.head(15)[["hero", "enemy", "item", "m_vs", "rate_all", "rate_vs", "lift"]].to_string(index=False))


if __name__ == "__main__":
    main()
