"""Automatický přepočet WPA pro aktuální update Deadlocku.

Každé spuštění (např. denně):
  1. Načte updaty ze Steam News (oznámení Valve s tagem `patchnotes`, appid 1422450) a doplní updaty bez
     patch notes: ručně z config/extra_updates.json a automaticky při změně compat_version běžících zápasů
     (historie v data/version_history.json, hranice = oznámení Valve, které změnu provázelo).
  2. Vybere okno = od nejnovějšího updatu, po kterém je v data lake (base soubory) aspoň --min-matches zápasů.
     Base soubory se skládají se zpožděním několika dnů, takže čerstvý update chvíli „čeká“ a stránka mezitím
     ukazuje okno od některého z předchozích updatů (do současnosti). Odhad zápasů: řádky × 0,85 / 12.
  3. Vybere base soubory okna deterministicky (hash klíče, max. ~--target-files souborů), smaže lokální soubory,
     které v manifestu už nejsou (data lake base soubory při skládání přestavuje), a stáhne chybějící.
  4. Pokud se nic nezměnilo, skončí se stavem `unchanged`. Jinak přepočítá celou pipeline, stáhne srovnání
     z deadlock-api, vyexportuje data stránky a zapíše stav `publish` do data/pipeline_state.json.
  5. Commitne a pushne reporty (--push).

Nové okno smaže lokální mezivýsledky předchozího (data/raw, data/states, data/purchase_wp, data/oof);
výsledky předchozího okna zůstávají v historii gitu.

    python scripts/update_pipeline.py [--major-only] [--force] [--push] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import math
import pathlib
import shutil
import subprocess
import sys
import time

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import lake  # noqa: E402

STATE = ROOT / "data/pipeline_state.json"
VERSIONS = ROOT / "data/version_history.json"
LOCK = ROOT / "data/pipeline.lock"
EXTRA = ROOT / "config/extra_updates.json"
PUSH = ROOT / "data/push_pending"   # commit, který se ještě nepodařilo pushnout
RAW = ROOT / "data/raw"
PY = sys.executable
STEAM = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=1422450&count=100&maxlength=1"
GIT_EMAIL = "87980523+t0maaash@users.noreply.github.com"


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def news() -> list[dict]:
    items = requests.get(STEAM, timeout=60).json()["appnews"]["newsitems"]
    return [n for n in items if n.get("feedname") == "steam_community_announcements"]


def track_versions(items: list[dict]) -> list[dict]:
    """Sleduje compat_version běžících zápasů (/v1/matches/active) v data/version_history.json.

    Valve občas vydá update hry bez oznámení s tagem patchnotes (např. sváteční event). Když se objeví nová
    compat_version, hranice nového okna = poslední oznámení Valve (libovolné) mezi posledním viděním staré verze
    a prvním viděním nové. Bez oznámení se změna jen zaloguje a hranici nedělá (drobné hotfixy by jinak okno
    zbytečně drobily); takovou změnu lze ručně přidat do config/extra_updates.json.
    """
    hist = json.loads(VERSIONS.read_text(encoding="utf-8")) if VERSIONS.exists() else {"versions": {}}
    now = int(time.time())
    try:
        active = requests.get("https://api.deadlock-api.com/v1/matches/active", timeout=60).json()
        if not isinstance(active, list):   # limit nebo chyba API přijde jako objekt
            raise ValueError(str(active)[:200])
    except (requests.RequestException, ValueError) as e:
        log(f"compat_version: /active nedostupné ({e})")
        active = []
    seen: dict[str, int] = {}
    for m in active:
        v = m.get("compat_version")
        if v is not None:
            seen[str(v)] = min(seen.get(str(v), m["start_time"]), m["start_time"])
    vers = hist["versions"]
    # před cyklem: dobíhající zápasy staré verze jí hned nastaví last_seen = teď a oznámení by se už nenašlo
    lo = max((x["last_seen"] for x in vers.values()), default=None)
    for v, first_start in seen.items():
        if v in vers:
            vers[v]["last_seen"] = now
            continue
        entry = {"first_seen": now, "first_start": first_start, "last_seen": now, "boundary": None}
        if lo is None:
            log(f"compat_version {v}: první záznam historie (bez hranice)")
        else:
            cand = [n for n in items if lo < int(n["date"]) <= now]
            if cand:
                n = max(cand, key=lambda n: int(n["date"]))
                patch = "patchnotes" in (n.get("tags") or [])
                entry["boundary"] = {"title": n["title"], "ts": int(n["date"]), "url": n.get("url", ""), "patchnotes": patch}
                log(f"compat_version {v}: nová verze, hranice = oznámení '{n['title']}'")
            else:
                log(f"compat_version {v}: nová verze bez oznámení Valve mezi {lo} a {now} – hranici nedělám "
                    f"(případně doplnit do config/extra_updates.json; první zápas nové verze start {first_start})")
        vers[v] = entry
    VERSIONS.parent.mkdir(parents=True, exist_ok=True)
    VERSIONS.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    return [e["boundary"] for e in vers.values() if e.get("boundary") and not e["boundary"].get("patchnotes")]


def updates(major_only: bool) -> list[dict]:
    """Hranice oken: oznámení s tagem patchnotes + updaty bez patch notes (config/extra_updates.json a
    automaticky z compat_version). Updaty do 6 h od oznámení s patch notes se sloučí do něj."""
    items = news()
    out = []
    for n in items:
        if "patchnotes" not in (n.get("tags") or []):
            continue
        if major_only and n["title"].lower().startswith("minor update"):
            continue
        out.append({"title": n["title"], "ts": int(n["date"]), "url": n.get("url", ""), "source": "patchnotes"})
    extra = json.loads(EXTRA.read_text(encoding="utf-8"))["updates"] if EXTRA.exists() else []
    extra = [{**e, "source": "config"} for e in extra] + [{**b, "source": "compat_version"} for b in track_versions(items)]
    for e in extra:
        if all(abs(e["ts"] - u["ts"]) > 6 * 3600 for u in out):
            out.append({"title": e["title"], "ts": int(e["ts"]), "url": e.get("url", ""), "source": e["source"]})
    return sorted(out, key=lambda u: u["ts"])


def out_name(f: dict) -> str:
    k = pathlib.PurePosixPath(f["key"])
    return f"{k.parent.name}_{k.stem}"


MATCHES_PER_ROW = 0.85 / 12   # podíl Normal Ranked/Unranked zápasů na řádek manifestu (změřeno na 16 souborech)


def est_matches(base: list[dict], start: int, end: int | None = None) -> float:
    tot = 0.0
    for f in base:
        lo, hi = f["min_start_time"], f["max_start_time"]
        a, b = max(lo, start), min(hi, end) if end else hi
        if b < a:
            continue
        tot += f["rows"] * MATCHES_PER_ROW * ((b - a) / (hi - lo) if hi > lo else 1.0)
    return tot


def pick_window(ups: list[dict], base: list[dict], min_matches: float) -> tuple[dict, dict | None]:
    """Nejnovější update, po kterém je (do dalšího updatu) aspoň min_matches zápasů.
    Okno končí dalším updatem, aby se nemíchaly verze hry; vrací (update, další update nebo None)."""
    for i in range(len(ups) - 1, -1, -1):
        nxt = ups[i + 1] if i + 1 < len(ups) else None
        if est_matches(base, ups[i]["ts"], nxt["ts"] if nxt else None) >= min_matches:
            return ups[i], nxt
    sys.exit("žádný update nemá zatím dost dat")


def select_files(base: list[dict], start: int, end: int | None, target: int) -> list[dict]:
    fs = [f for f in base if f["max_start_time"] >= start and (end is None or f["min_start_time"] < end)]
    n = max(1, math.ceil(len(fs) / target))
    sel = [f for f in fs if int(hashlib.sha1(f["key"].encode()).hexdigest()[:8], 16) % n == 0]
    return sorted(sel, key=lambda f: f["min_start_time"]), len(fs), n


def ingest(files: list[dict], start: int, end: int | None) -> None:
    spec = importlib.util.spec_from_file_location("ingest_sample", ROOT / "scripts/ingest_sample.py")
    ing = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ing)
    con = lake.connect()
    upper = f"AND epoch(start_time) < {end}" if end else ""
    for i, f in enumerate(files, 1):
        out = RAW / f"{out_name(f)}.parquet"
        if out.exists():
            continue
        lake.create_views(con, [f])
        tmp = out.with_suffix(".tmp")
        con.execute(f"""
        COPY (
          SELECT {', '.join(ing.COLUMNS)} FROM match_player
          WHERE game_mode = 'Normal' AND match_mode IN ('Ranked', 'Unranked') AND match_outcome = 'TeamWin'
            AND epoch(start_time) >= {start} {upper}
          QUALIFY row_number() OVER (PARTITION BY match_id, account_id ORDER BY created_at DESC) = 1
        ) TO '{tmp.as_posix()}' (FORMAT parquet, COMPRESSION zstd)
        """)
        tmp.replace(out)
        log(f"  stažen {i}/{len(files)}: {out.name}")


def run(*cmd: str) -> None:
    log("  $ " + " ".join(cmd))
    t0 = time.time()
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-6:])
    log(f"    ({time.time() - t0:.0f} s) {tail}")
    if r.returncode:
        raise SystemExit(f"selhalo: {' '.join(cmd)}\n{r.stderr[-3000:]}")


API_MAX_WAIT = 3 * 3600   # s; nejdelší celkové čekání na obnovení limitu deadlock-api


def fetch_api(start: int, end: int | None) -> None:
    url = f"https://api.deadlock-api.com/v1/analytics/item-wpa-stats?min_unix_timestamp={start}&half_life_days=0"
    if end:
        url += f"&max_unix_timestamp={end}"
    deadline = time.time() + API_MAX_WAIT
    while True:
        r = requests.get(url, timeout=300)
        if r.status_code != 429:
            break
        # hodinový limit IP (může ho vyčerpat souběžné stahování): počkat, kolik API řekne
        retry = r.headers.get("retry-after", "")
        wait = max(5, int(retry) + 2) if retry.isdigit() else 60
        if time.time() + wait > deadline:
            break
        log(f"  limit deadlock-api (429), čekám {wait} s")
        time.sleep(wait)
    r.raise_for_status()
    (ROOT / "reports/deadlock_api_item_wpa.json").write_text(json.dumps(r.json()), encoding="utf-8")


def update_own(new_data: bool) -> None:
    """Modely poradce, vlastní rozbory a buildy (jen místně). Selhání nesmí zastavit publikaci stránky."""
    model = ROOT / "data/models/context_hgb.joblib"
    before = model.stat().st_mtime if model.exists() else 0
    try:   # sám pozná, jestli je potřeba (nový patch nebo jiné předměty)
        run(PY, "scripts/refresh_models.py")
    except (Exception, SystemExit) as e:  # noqa: BLE001 – run() hlásí selhání přes SystemExit
        log(f"obnova modelů selhala ({e}); poradce dál používá předchozí, zkusí se při příštím spuštění")
    if new_data:   # vliv soupeřů a podklady plánovače z nového okna; při selhání zůstanou předchozí
        for script in ("scripts/build_matchups.py", "scripts/build_plan_data.py"):
            try:
                run(PY, script)
            except (Exception, SystemExit) as e:  # noqa: BLE001
                log(f"{script} selhal ({e}); zůstávají předchozí data")
    if (ROOT / "data/postgame/history").exists():   # vlastní zkušenost: jen kdo si ji jednou zapnul (own_history.py)
        try:
            run(PY, "scripts/own_history.py")
            run(PY, "scripts/personal_model.py")
        except (Exception, SystemExit) as e:  # noqa: BLE001
            log(f"vlastní historie se neobnovila ({e}); zůstává předchozí")
    if not new_data and (model.stat().st_mtime if model.exists() else 0) == before:
        return
    try:
        run(PY, "scripts/build_postgame_ref.py")
        if (ROOT / "data/postgame/raw").exists():
            run(PY, "scripts/analyze_match.py", "--rescore")
    except (Exception, SystemExit) as e:  # noqa: BLE001
        log(f"přepočet vlastních buildů selhal ({e}); zůstávají předchozí")


def commit(msg: str) -> None:
    """Commitne a pushne reporty. Chyba gitu (třeba výpadek sítě) nesmí zastavit zbytek přepočtu; push se příště zopakuje."""
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        git("add", "reports", "data/tags")
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode:
            git("-c", f"user.email={GIT_EMAIL}", "commit", "-q", "-m",
                msg + "\n\nCo-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>")
            PUSH.touch()
        if PUSH.exists():
            git("push", "-q", "origin", "main")
            PUSH.unlink()
            log("reporty commitnuté a pushnuté")
    except subprocess.CalledProcessError as e:
        log(f"git selhal, zkusí se při příštím spuštění: {e.stderr.strip()[-300:]}")


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        import os
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock() -> None:
    """Dva souběžné přepočty si mažou mezivýsledky (data/oof, data/states) – druhý běh skončí hned."""
    import atexit
    import os
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().strip())
        except ValueError:
            pid = 0
        if pid and pid_alive(pid):
            sys.exit(f"přepočet už běží (PID {pid}); končím")
        log(f"odstraňuji zastaralý zámek (PID {pid} neběží)")
    LOCK.write_text(str(os.getpid()))
    atexit.register(lambda: LOCK.unlink(missing_ok=True))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--major-only", action="store_true", help="ignorovat 'Minor Update'")
    ap.add_argument("--min-matches", type=float, default=200_000, help="min. odhad zápasů v okně")
    ap.add_argument("--target-files", type=int, default=16, help="max. počet base souborů (paměť ~16 GB RAM)")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--push", action="store_true", help="commit + push reportů")
    ap.add_argument("--dry-run", action="store_true", help="jen vypsat okno a soubory")
    args = ap.parse_args()
    if not args.dry_run:
        acquire_lock()

    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    base = [f for f in lake.table_files("match_player") if f["kind"] == "base" and f.get("max_start_time")]
    ups = updates(args.major_only)
    w, nxt = pick_window(ups, base, args.min_matches)
    end = nxt["ts"] if nxt else None
    files, n_window, every = select_files(base, w["ts"], end, args.target_files)
    names = sorted(out_name(f) for f in files)
    iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")  # noqa: E731
    log(f"okno: {w['title']} od {iso(w['ts'])}" + (f" do {iso(end)}" if end else " (aktuální)")
        + f"; base souborů {n_window}, vybráno {len(files)} (každý ~{every}.), "
        f"odhad zápasů v okně {est_matches(base, w['ts'], end):,.0f}")
    for u in ups[-4:]:
        log(f"  update {iso(u['ts'])}  {u['title']}  [{u['source']}]  odhad zápasů od něj {est_matches(base, u['ts']):,.0f}")
    if nxt:
        log(f"novější update {nxt['title']} ({iso(nxt['ts'])}) zatím nemá dost dat; okno proto končí jeho začátkem")
    if args.dry_run:
        return

    new_window = state.get("window_start") != w["ts"]
    if not args.force and not new_window and state.get("files") == names and state.get("window_end") == end:
        state.update(status="publish" if not state.get("published") else "unchanged", checked_at=int(time.time()))
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        log("beze změny")
        update_own(new_data=False)
        if args.push:
            commit("Obnova modelů poradce")
        return

    # Okno, pro které jsou data v data/raw. Po nedokončeném běhu je novější než pipeline_state.json; bez něj by se při každém
    # dalším pokusu smazala a stahovala znovu.
    work = RAW / "window.json"
    raw_start, raw_end = json.loads(work.read_text(encoding="utf-8")) if work.exists() else (state.get("window_start"),
                                                                                             state.get("window_end"))
    if raw_start != w["ts"]:
        log("nové okno: mažu lokální mezivýsledky předchozího")
        for d in ("data/raw", "data/states", "data/purchase_wp", "data/oof"):
            shutil.rmtree(ROOT / d, ignore_errors=True)
    RAW.mkdir(parents=True, exist_ok=True)
    # posunul se konec okna (update doplněný dodatečně): soubory, které přes něj sahají, jsou oříznuté jinde
    cut = min((e for e in (end, raw_end) if e), default=None) if end != raw_end else None
    keep = {out_name(f) for f in files if cut is None or f["max_start_time"] < cut}
    for p in RAW.glob("*.parquet"):
        if p.stem not in keep:
            log(f"  zastaralý soubor (už není v manifestu/okně nebo se změnil konec okna): {p.name}")
            p.unlink()
            for k in ("heroes", "purchase", "train"):
                (ROOT / "data/states" / k / p.name).unlink(missing_ok=True)
    work.write_text(json.dumps([w["ts"], end]), encoding="utf-8")

    ingest(files, w["ts"], end)
    run(PY, "scripts/build_states.py", "data/raw/*.parquet")
    run(PY, "scripts/crossfit_wpa.py")
    run(PY, "scripts/hero_wpa.py")
    fetch_api(w["ts"], end)
    run(PY, "scripts/compare_deadlock_api.py")
    run(PY, "scripts/compare_deadlock_api.py", "--ours", "reports/wpa_items_hero_adjusted.csv", "--suffix", "_hero_adjusted")
    run(PY, "scripts/placebo_wpa.py")
    run(PY, "scripts/skill_wpa.py")

    import duckdb
    n_matches = duckdb.connect().sql("SELECT count(DISTINCT match_id) FROM 'data/states/heroes/*.parquet'").fetchall()[0][0]
    state = {"window_title": w["title"], "window_start": w["ts"], "window_end": end, "window_url": w["url"],
             "window_source": w["source"], "window_end_title": nxt["title"] if nxt else None,
             "files": names, "every": every, "matches": n_matches, "computed_at": int(time.time()),
             "status": "publish", "published": False, "previous": state.get("window_title")}
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    run(PY, "scripts/export_dashboard.py")
    try:  # volby top hráčů pro živého poradce (nové okno); výpadek API nesmí zastavit publikaci
        run(PY, "scripts/build_pro_counters.py")
    except (Exception, SystemExit) as e:  # noqa: BLE001 – run() hlásí selhání přes SystemExit
        print(f"build_pro_counters selhal ({e}); poradce použije stará data top hráčů", flush=True)
    if args.push:
        commit(f"Automatický přepočet: {w['title']} ({n_matches:,} zápasů)")
    update_own(new_data=True)
    if args.push:
        commit("Obnova modelů poradce")
    log(f"hotovo: {n_matches:,} zápasů, stav 'publish'")


if __name__ == "__main__":
    main()
