"""Kontrola 1 fáze B: dá rozbor z finálních dat ve stejném čase totéž, co při hře ukazoval živý poradce?

Porovnává logy data/live/advisor_<id>.jsonl se stavem složeným z data/postgame/raw/<id>.json.gz (po ~60 s hry):
moje předměty v ruce, šance na výhru a prvních 6 doporučení v každém tieru.

    python scripts/postgame_parity.py
"""
from __future__ import annotations

import gzip
import json
import pathlib
import sys

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import advisor  # noqa: E402
import gamelog  # noqa: E402
import postgame_analysis as pa  # noqa: E402


def read_log(log: pathlib.Path) -> list[dict]:
    rows = []
    for x in log.read_bytes().split(b"\n") if log.exists() else []:
        try:
            rows.append(json.loads(x))
        except ValueError:   # prázdný nebo nedopsaný řádek po násilném ukončení
            continue
    return rows


def main() -> None:
    a, me = advisor.load_assets(), gamelog.account_id()
    known = set(a.items.index)
    out = []
    parts_shown = shown = 0
    for f in sorted((ROOT / "data/postgame/raw").glob("*.json.gz")):
        mid = f.name.split(".")[0]
        log = ROOT / f"data/live/advisor_{mid}.jsonl"
        rows = read_log(log)
        if not rows:
            continue
        m = pa.Match(json.loads(gzip.decompress(f.read_bytes())), known)
        last = -60.0
        for r in rows:
            t = r["game_s"]
            if t - last < 60 or t > m.duration:
                continue
            last = t
            players, dmg = m.state(t)
            cand, ctx = advisor.score_candidates(a, players, me, t, dmg)
            mine, live = set(m.owned(me, t)), set(r["my_items"]) & known
            hidden = set().union(*(a.parts.get(i, set()) for i in live)) if live else set()
            rec = {"match": mid, "t": t, "items": mine == live, "items_diff": len(mine ^ live),
                   "wp_diff": abs(ctx["pre_wp"] - r["win_prob"])}
            hits = []
            for tier, ids in r["recs"].items():
                shown += len(ids)
                parts_shown += len(set(ids) & hidden)
                g = cand[cand.tier == int(tier)].combo.sort_values(ascending=False)
                ok = [i for i in ids if i not in hidden]
                if ok:
                    hits.append(len(set(ok) & set(g.index[:6])) / len(ok))
                    rec.setdefault("first", []).append(ids[0] in set(g.index[:3]))
            rec["top6"] = float(np.mean(hits))
            rec["first"] = float(np.mean(rec["first"]))
            out.append(rec)
    d = pd.DataFrame(out)
    s = d.groupby("match").agg(snimku=("t", "size"), stejne_predmety=("items", "mean"), rozdil_sance=("wp_diff", "mean"),
                               shoda_top6=("top6", "mean"), prvni_v_top3=("first", "mean"))
    s.loc["celkem"] = [len(d), d["items"].mean(), d.wp_diff.mean(), d.top6.mean(), d["first"].mean()]
    print(s.to_string(float_format=lambda v: f"{v:.2f}"))
    print(f"živý poradce ukázal součástku už vylepšeného předmětu: {parts_shown} z {shown} doporučení")
    s.to_csv(ROOT / "data/postgame/parity.csv")   # čísla vlastních zápasů, zůstává místně


if __name__ == "__main__":
    main()
