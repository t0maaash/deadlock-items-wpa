"""Rozbor vlastních dohraných zápasů: spočítá, uloží a vypíše (fáze B z PLAN_POSTGAME.md).

    python scripts/analyze_match.py                # všechny stažené zápasy, které ještě nemají rozbor
    python scripts/analyze_match.py 159550246      # vypsat (a přepočítat) jeden zápas
    python scripts/analyze_match.py --all          # přepočítat všechny

Vstup: data/postgame/raw (scripts/postgame.py), výstup: data/postgame/analysis/<id>.json. Nic se nikam neposílá.
"""
from __future__ import annotations

import argparse
import gzip
import json
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import advisor  # noqa: E402
import gamelog  # noqa: E402
import postgame_analysis as pa  # noqa: E402

RAW, OUT = ROOT / "data/postgame/raw", ROOT / "data/postgame/analysis"


def mmss(t: float) -> str:
    return f"{int(t) // 60}:{int(t) % 60:02d}"


def text(r: dict) -> str:
    q, d = r["quality"], r["damage"]
    L = [f"=== {r['match_id']}  {time.strftime('%d.%m. %H:%M', time.localtime(r['start_time']))}  {r['hero']}  "
         f"{'VÝHRA' if r['won'] else 'PROHRA'}  {mmss(r['duration_s'])}  K/D/A {'/'.join(map(str, r['kda']))}",
         f"Proti: {', '.join(r['enemies'])}"]
    if q["n"]:
        L.append(f"Nákupy: {q['n']}, v top 3 {q['top3']:.0%}, průměrná ztráta {q['gap']} pb"
                 + (f" – lepší než {q['better_than']} % hráčů{' stejného hrdiny' if q['vs_hero'] else ''}" if "better_than" in q else ""))
    for title, idx in (("Nejlepší nákupy", r["good"]), ("Nejslabší nákupy", r["weak"])):
        L.append(title + ":" + ("" if idx else " žádné"))
        for i in idx:
            b = r["buys"][i]
            L.append(f"  {mmss(b['t'])} {b['name']} (T{b['tier']}, {b['rank']}. z {b['n']}, ztráta {b['gap']} pb)"
                     + (f" – {'; '.join(b['why'])}" if b["why"] else ""))
            if title.startswith("Nejslabší"):
                L += [f"        lepší: {x['name']}" + (f" – {'; '.join(x['why'])}" if x["why"] else "")
                      for x in b["better"][:2]]
    late = [x for x in r["timing"] if x["pct"] >= 75]
    L.append("Pozdě koupené: " + (", ".join(f"{x['name']} {mmss(x['t'])} (obvykle {mmss(x['median'])})" for x in late) or "nic"))
    L.append(f"Dostal jsem {d['total']:,} poškození: " + ", ".join(f"{k} {v:.0%}" for k, v in d["types"].items() if v >= 0.01))
    L += [f"  {e['hero']}: {e['share']:.0%}, zabil mě {e['kills']}×, bullet {e['bullet']:.0%} / spirit {e['spirit']:.0%}"
          for e in d["enemies"][:3]]
    for g in ("bullet", "spirit"):
        L.append(f"  obrana proti {g}: " + (", ".join(f"{x['name']} {mmss(x['t'])}" for x in d["defence"][g]) or "žádná"))
    for b in [x for x in r["bench"] if x["t"] in (900, 1800)] or r["bench"][-1:]:
        L.append(f"V {b['t'] // 60}. min: souly {b['net_worth']['v']:,} (medián {b['net_worth']['median']:,}, percentil "
                 f"{b['net_worth']['pct']}), smrti {b['deaths']['v']} (medián {b['deaths']['median']}), "
                 f"neutraceno {b['unspent']['v']:,} (percentil {b['unspent']['pct']})")
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("match_id", type=int, nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--account", type=int, help="váš account id (jinak z account_*.stats)")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    files = [RAW / f"{m}.json.gz" for m in args.match_id] or sorted(RAW.glob("*.json.gz"))
    if not (args.all or args.match_id):
        files = [f for f in files if not (OUT / f"{f.name.split('.')[0]}.json").exists()]
    if not files:
        print("žádný nový zápas k rozboru (všechny přepočítá --all)")
        return
    a, ref = advisor.load_assets(), pa.load_ref()
    me = args.account or gamelog.account_id()
    for f in files:
        if not f.exists():
            print(f"{f.name}: zápas není stažený (scripts/postgame.py)")
            continue
        data = json.loads(gzip.decompress(f.read_bytes()))
        if data["match_info"]["game_mode"] != 1 or len(data["match_info"]["players"]) != 12:
            print(f"{f.name}: není normální hra 6 na 6, přeskakuji")
            continue
        r = pa.analyze(a, ref, data, me)
        (OUT / f"{r['match_id']}.json").write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
        print(text(r), end="\n\n")


if __name__ == "__main__":
    main()
