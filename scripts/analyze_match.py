"""Rozbor vlastních dohraných zápasů: spočítá, uloží a vypíše (fáze B z PLAN_POSTGAME.md).

    python scripts/analyze_match.py                # všechny stažené zápasy, které ještě nemají rozbor
    python scripts/analyze_match.py 159550246      # vypsat (a přepočítat) jeden zápas
    python scripts/analyze_match.py --all          # přepočítat všechny
    python scripts/analyze_match.py --rescore      # po nových datech (volá update_pipeline.py): rozbory z aktuálního patche
                                                   # celé, u starších her jen hodnocení pro návrhy buildu

Vstup: data/postgame/raw (scripts/postgame.py), výstup: data/postgame/analysis/<id>.json a
data/postgame/rozbor.html (stránka s posledními zápasy, funguje i bez spouštěče). Nic se nikam neposílá.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import advisor  # noqa: E402
import build_store  # noqa: E402
import builds  # noqa: E402
import gamelog  # noqa: E402
import personal_model  # noqa: E402
import postgame_analysis as pa  # noqa: E402
from postgame_analysis import mmss  # noqa: E402

RAW, OUT = ROOT / "data/postgame/raw", ROOT / "data/postgame/analysis"
HTML = ROOT / "data/postgame/rozbor.html"
KEEP = 30   # kolik posledních zápasů dát do rozbor.html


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
    L[2:2] = [f"→ {x}" for x in r["takeaways"]]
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


def save(path: pathlib.Path, content: str) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")   # spouštěč a denní aktualizace mohou běžet zároveň
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def data_window() -> dict:
    """Patch, ze kterého jsou aktuální WPA."""
    state = ROOT / "data/pipeline_state.json"
    s = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    return {"start": s.get("window_start", 0), "title": s.get("window_title", "")}


def keep_verdict(old: dict, new: dict) -> dict:
    """Rozbor hry ze staršího patche zůstane, jaký byl (platil pro tehdejší hru); nové je jen hodnocení pro build."""
    diff = {(b["t"], b["item_id"]): b["diff"] for b in new["buys"]}
    for b in old["buys"]:
        b["diff"] = diff.get((b["t"], b["item_id"]), {})
    return old


def update_builds(a: advisor.Assets, ref: pa.Ref) -> None:
    """Vlastní buildy a návrhy výměn z posledních her. Starší patch nevadí, hry se přehodnocují (--rescore)."""
    heroes: dict[int, list[dict]] = {}
    for f in sorted(OUT.glob("*.json"), key=lambda f: int(f.stem)):
        r = json.loads(f.read_text(encoding="utf-8"))
        if "skipped" not in r and len(r["buys"]) >= 8:   # nedohrané hry build zkreslují
            heroes.setdefault(r["hero_id"], []).append(r)
    pick = builds.pick_rates()
    with build_store.Builds() as b:
        for hero, games in heroes.items():
            h = builds.update_hero(b.data.get(str(hero)), hero, games, a, ref.timing, pick, time.time(), data_window())
            if h:
                b.data[str(hero)] = h


def write_html() -> None:
    """Stejná stránka s vloženými daty: jde otevřít i po vypnutí hry, kdy spouštěč neběží."""
    data = {}
    for f in sorted(OUT.glob("*.json"), key=lambda f: -int(f.stem))[:KEEP]:
        d = json.loads(f.read_text(encoding="utf-8"))
        if "skipped" not in d:
            data[f.stem] = d
        for b in d.get("buys", []):
            b.pop("diff", None)   # stránka to nepotřebuje
    blob = json.dumps({"matches": data, "builds": build_store.load()}, ensure_ascii=False).replace("</", "<\\/")
    page = (ROOT / "src/advisor_page.html").read_text(encoding="utf-8")
    save(HTML, page.replace("window.EMBED = null;", f"window.EMBED = {blob};"))


def one(f: pathlib.Path, a: advisor.Assets, ref: pa.Ref, me: int, rescore: bool) -> None:
    """Rozebere, uloží a vypíše jeden stažený zápas."""
    data = json.loads(gzip.decompress(f.read_bytes()))
    if data["match_info"]["game_mode"] != 1 or len(data["match_info"]["players"]) != 12:
        print(f"{f.name}: není normální hra 6 na 6, přeskakuji")
        save(OUT / f"{f.name.split('.')[0]}.json", json.dumps({"skipped": "není normální hra 6 na 6"}))
        return
    r = pa.analyze(a, ref, data, me)
    out = OUT / f"{r['match_id']}.json"
    if rescore and out.exists() and r["start_time"] < data_window()["start"]:
        r = keep_verdict(json.loads(out.read_text(encoding="utf-8")), r)
    save(out, json.dumps(r, ensure_ascii=False))
    print(f"{r['match_id']} přehodnocen" if rescore else text(r) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("match_id", type=int, nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--rescore", action="store_true")
    ap.add_argument("--account", type=int, help="váš account id (jinak z account_*.stats)")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    files = [RAW / f"{m}.json.gz" for m in args.match_id] or sorted(RAW.glob("*.json.gz"))
    if not (args.all or args.rescore or args.match_id):
        files = [f for f in files if not (OUT / f"{f.name.split('.')[0]}.json").exists()]
    if not files:
        print("žádný nový zápas k rozboru (všechny přepočítá --all)")
        return
    a, ref = advisor.load_assets(), pa.load_ref()
    me = args.account or gamelog.account_id()
    failed = []
    for f in files:
        if not f.exists():
            print(f"{f.name}: zápas není stažený (scripts/postgame.py)")
            continue
        try:
            one(f, a, ref, me, args.rescore)
        except Exception as e:  # noqa: BLE001 – jeden zápas, který nejde rozebrat, nesmí zablokovat ostatní
            failed.append(f"{f.name}: {e!r}")
    update_builds(a, ref)
    write_html()
    try:   # nový zápas hned přidat do osobní zkušenosti (tempo, bilance, předměty)
        personal_model.main()
    except Exception as e:  # noqa: BLE001 – rozbor je hotový, kvůli tomuhle nesmí skončit chybou
        print(f"osobní zkušenost se neobnovila: {e!r}")
    if failed:   # ostatní zápasy jsou hotové; chybu zapíše spouštěč do data/postgame/errors.log
        sys.exit("nepodařilo se rozebrat " + "; ".join(failed))


if __name__ == "__main__":
    main()
