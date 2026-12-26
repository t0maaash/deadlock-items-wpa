"""Data vlastních zápasů po dohrání (fáze A z PLAN_POSTGAME.md): seznam zápasů a stahování metadat s opakováním.

    python scripts/postgame.py              # projít console.log, stáhnout, co je na řadě, a vypsat přehled
    python scripts/postgame.py --backfill   # navíc přidat zápasy ze starých logů data/live/advisor_*.jsonl
    python scripts/postgame.py --retry      # nečekat na naplánovaný čas (zkusí i zápasy označené jako chybějící)

Při hře to samé dělá na pozadí scripts/advisor_service.py (třída Collector). Jen standardní knihovna.

- data/postgame/matches.json – seznam zápasů a jejich stav, data/postgame/raw/<id>.json.gz – metadata z API.
- Na API jde jen číslo zápasu. Vlastní hráč se hledá až ve staženém souboru.
- Dotazy jdou nejdřív jen do úložiště API (disable_steam). Dotaz, při kterém si API zápas vyžádá od Steamu, má limit
  2 za hodinu na IP adresu, proto se posílá zřídka.
"""
from __future__ import annotations

import argparse
import gzip
import json
import msvcrt
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import gamelog  # noqa: E402

DIR = ROOT / "data/postgame"
API = "https://api.deadlock-api.com/v1/matches/{}/metadata"
STEAM_PER_H = 2              # limit API na dotazy přes Steam
STEAM_GAP_S = 10 * 60        # stejný zápas znovu nejdřív po téhle době
SHORT_S = 5 * 60             # kratší pobyt v zápase = nejspíš zrušená hra, na ni Steam neplýtvat
STEAM_AFTER_S = 5 * 60       # hned po konci je Steam ještě mít nemusí
STEAM_TRIES = 6              # na jeden zápas
GIVE_UP_S = 14 * 86400
STALE_S = 3 * 3600           # „hraje se“ bez konce v logu: hra spadla nebo se log přepsal


def wait_s(age: float) -> float:
    """Za jak dlouho zkusit znovu podle doby od konce zápasu."""
    for limit, pause in ((15 * 60, 60), (2 * 3600, 5 * 60), (86400, 30 * 60)):
        if age < limit:
            return pause
    return 6 * 3600


class Busy(Exception):
    pass


class Store:
    """matches.json pod zámkem, aby se spouštěč a ruční spuštění nepřepisovaly."""

    def __init__(self, folder: pathlib.Path = DIR):
        self.dir = folder

    def __enter__(self) -> "Store":
        (self.dir / "raw").mkdir(parents=True, exist_ok=True)
        self.lock = (self.dir / "lock").open("a+b")
        self.lock.seek(0)
        try:
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.lock.close()
            raise Busy from None
        path = self.dir / "matches.json"
        d = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.matches: dict[str, dict] = d.get("matches", {})
        self.meta: dict = d.get("meta", {})
        self.before = json.dumps(d, sort_keys=True)
        return self

    def save(self) -> None:
        d = {"meta": self.meta, "matches": self.matches}
        now = json.dumps(d, sort_keys=True)
        if now != self.before:
            tmp = self.dir / "matches.json.tmp"
            tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.dir / "matches.json")
            self.before = now

    def __exit__(self, *exc) -> None:
        try:
            self.save()
        finally:
            self.lock.seek(0)
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
            self.lock.close()

    def raw(self, mid: str) -> pathlib.Path:
        return self.dir / f"raw/{mid}.json.gz"


def add(st: Store, mid: int, **kw) -> dict:
    return st.matches.setdefault(str(mid), {"status": "hraje se", "tries": 0, "steam_tries": 0, **kw})


def finish(m: dict, ended_at: float | None) -> None:
    if m["status"] == "hraje se":
        m.update(status="čeká na data", ended_at=ended_at, next_try=0)


class LogReader:
    """Čte console.log přírůstkově; hra ho při každém spuštění začíná psát znovu."""

    def __init__(self, path: pathlib.Path):
        self.path, self.pos, self.head = path, 0, b""

    def events(self, now: float) -> list[tuple[str, int, float]]:
        if not self.path.exists():
            return []
        out = []
        with self.path.open("rb") as f:
            head = f.read(200)
            if not head.startswith(self.head) or self.path.stat().st_size < self.pos:
                self.pos = 0
            self.head = head
            f.seek(self.pos)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.pos += len(line)
                ev = gamelog.log_event(line)
                if ev:
                    out.append((*ev, gamelog.line_time(line, now) or now))
        return out


def scan_log(st: Store, reader: LogReader, now: float) -> None:
    for kind, mid, t in reader.events(now):
        if kind == "join":
            for other, m in st.matches.items():   # nový zápas = předchozí už skončil
                if other != str(mid):
                    finish(m, None)
            m = add(st, mid, joined_at=t)
            if m["status"] == "čeká na data" and t > (m.get("ended_at") or 0):   # návrat do zápasu
                m.update(status="hraje se")
        elif kind == "end" and str(mid) in st.matches:
            finish(st.matches[str(mid)], t)
        elif kind == "exit":
            for m in st.matches.values():
                finish(m, t)
    for m in st.matches.values():
        if now - m.get("joined_at", now) > STALE_S:
            finish(m, None)


def request(mid: str, steam: bool) -> tuple[int, bytes]:
    url = API.format(mid) + ("" if steam else "?disable_steam=true")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "python"}), timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]
    except OSError as e:
        return 0, str(e).encode()


def accept(st: Store, mid: str, m: dict, body: bytes, me: int, now: float) -> None:
    d = json.loads(body)
    i = d["match_info"]
    end = i["start_time"] + i["duration_s"]
    p = next((p for p in i["players"] if p["account_id"] == me), None)
    new = dict(status="hotovo" if p else "cizí zápas", fetched_at=now, start_time=i["start_time"], real_end=end,
               game_mode=i["game_mode"], match_mode=i["match_mode"], duration_s=i["duration_s"])
    if p:
        new.update(hero_id=p["hero_id"], won=p["team"] == i["winning_team"],
                   build_id=(d.get("hero_build_ids") or {}).get(str(me)))
        tmp = st.raw(mid).with_suffix(".tmp")
        tmp.write_bytes(gzip.compress(body))
        os.replace(tmp, st.raw(mid))
    m.update(new)   # až po uložení souboru: „hotovo“ bez souboru by se už nikdy nestáhlo
    m.pop("next_try", None)
    m.pop("error", None)


def fetch_due(st: Store, me: int, now: float, retry: bool = False, get=request) -> int:
    """Zkusí stáhnout zápasy, které jsou na řadě. Vrací počet nově stažených."""
    done = 0
    for mid, m in sorted(st.matches.items(), key=lambda kv: -int(kv[0])):
        if retry and m["status"] == "chybí":
            m.update(status="čeká na data", steam_tries=0)
        if m["status"] != "čeká na data" or (now < m.get("next_try", 0) and not retry):
            continue
        age = now - (m.get("ended_at") or m.get("joined_at") or now)
        code, body = get(mid, False)
        used = [t for t in st.meta.get("steam_log", []) if now - t < 3660]
        # „metadata not found“ = API už zápas od Steamu zná a čeká jen na soubor, další dotaz na Steam nepomůže
        useful = b"salts" in body and not (m.get("ended_at") and m.get("joined_at") and "source" not in m
                                           and m["ended_at"] - m["joined_at"] < SHORT_S)
        if code not in (200, 429, 0) and useful and age > STEAM_AFTER_S and m["steam_tries"] < STEAM_TRIES \
                and len(used) < STEAM_PER_H and now - m.get("steam_at", 0) > STEAM_GAP_S:
            st.meta["steam_log"] = used + [now]
            m["steam_at"] = now
            m["steam_tries"] += 1
            code, body = get(mid, True)
        m["tries"] += 1
        if code == 200:
            try:
                accept(st, mid, m, body, me, now)
                done += 1
            except (ValueError, KeyError, TypeError, OSError) as e:
                code, body = 200, f"zápas se nepodařilo zpracovat: {e!r}".encode()
        if m["status"] == "čeká na data":
            m.update(last_miss=now, next_try=now + wait_s(age), error=f"{code}: {body.decode('utf-8', 'replace')[:160]}")
            if age > GIVE_UP_S:
                m.update(status="chybí")
        st.save()
    return done


class Collector:
    """Pro spouštěč: jeden průchod logem a stahováním; krátký, když se nic neděje."""

    def __init__(self, folder: pathlib.Path = DIR, log: pathlib.Path | None = None):
        self.folder = folder
        self.reader = LogReader(log or gamelog.GAME / "console.log")

    def step(self) -> int:
        now = time.time()
        pos, head = self.reader.pos, self.reader.head
        try:
            with Store(self.folder) as st:
                scan_log(st, self.reader, now)
                st.save()
                return fetch_due(st, gamelog.account_id(), now)
        except Busy:
            return 0
        except BaseException:
            self.reader.pos, self.reader.head = pos, head   # události příště přečíst znovu
            raise


def backfill(st: Store) -> None:
    for f in (ROOT / "data/live").glob("advisor_*.jsonl"):
        if (mid := f.stem.split("_")[1]).isdigit():
            t = f.stat().st_mtime
            if mid not in st.matches:
                finish(add(st, int(mid), joined_at=t, source="log poradce"), t)


def fmt(t: float | None) -> str:
    return time.strftime("%d.%m. %H:%M", time.localtime(t)) if t else "?"


def summary(st: Store) -> str:
    rows = []
    for mid, m in sorted(st.matches.items(), key=lambda kv: int(kv[0])):
        if m["status"] == "cizí zápas":
            continue
        line = f"{mid}  {fmt(m.get('real_end') or m.get('ended_at') or m.get('joined_at'))}  {m['status']}"
        if m["status"] == "hotovo":
            line += f"  hrdina {m['hero_id']}  {'výhra' if m['won'] else 'prohra'}  {m['duration_s'] // 60} min"
            line += "" if m["game_mode"] == 1 else "  (Street Brawl nebo jiný režim)"
            if m.get("last_miss"):
                line += f"  data {(m['last_miss'] - m['real_end']) / 60:.0f}–{(m['fetched_at'] - m['real_end']) / 60:.0f} min po konci"
        elif m.get("error"):
            line += f"  pokusů {m['tries']}, další {fmt(m.get('next_try'))}, naposledy {m['error']}"
        rows.append(line)
    return "\n".join(rows) or "zatím žádné zápasy"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--retry", action="store_true")
    ap.add_argument("--account", type=int, help="váš account id (jinak z account_*.stats)")
    args = ap.parse_args()
    now = time.time()
    try:
        with Store() as st:
            scan_log(st, LogReader(gamelog.GAME / "console.log"), now)
            if args.backfill:
                backfill(st)
            fetch_due(st, args.account or gamelog.account_id(), now, args.retry)
            print(summary(st))
    except Busy:
        raise SystemExit("seznam zápasů právě používá spouštěč, zkuste to za chvíli")


if __name__ == "__main__":
    main()
