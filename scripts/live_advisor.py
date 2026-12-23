"""Fáze 4: živý poradce předmětů. Najde váš zápas, čte živý přenos a ukazuje doporučení na webové stránce.

    python scripts/live_advisor.py                 # najde zápas v console.log (spouštěcí volba -condebug)
    python scripts/live_advisor.py --match-id 123  # konkrétní zápas
    python scripts/live_advisor.py --demo          # cizí běžící zápas z top 200, „já“ = první hráč (test)

Stránka: http://localhost:8765 a z telefonu ve stejné Wi-Fi http://<IP počítače>:8765 (vypíše se při startu).

- Číslo účtu se čte z lokálního account_<id>.stats a nikam se neposílá (jen se jím vybírá hráč z přenosu).
- Zápas se najde v console.log hry řádkem „match_id=…“ při připojení na server; konec „Lobby … destroyed“.
- Přenos má zpoždění ~2 min (fáze 0), takže doporučení odpovídají stavu před ~2 minutami.
- Každé doporučení a vaše předměty se logují do data/live/advisor_<match_id>.jsonl (kontrola po zápasech).
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import pathlib
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
import advisor  # noqa: E402
from live_probe import API, CLOCK_SQL, PLAYER_SQL, TICKRATE, decode_upgrade, pick_match, sse  # noqa: E402

GAME = pathlib.Path(r"C:\Program Files (x86)\Steam\steamapps\common\Deadlock\game\citadel")
MATCH_RE = re.compile(r"match_id=(\d+)")
END_RE = re.compile(r"Lobby \d+ for Match (\d+) destroyed")
STATE: dict = {"status": "startuji", "updated": None, "rec": None, "match_id": None, "delay_s": None}
LOCK = threading.Lock()
OPTS = {"top_n": 6, "pro_weight": advisor.PRO_W}


def set_state(**kw) -> None:
    with LOCK:
        STATE.update(kw, updated=time.time())


def account_id() -> int:
    files = sorted(GAME.glob("account_*.stats"), key=lambda p: p.stat().st_mtime)
    if not files:
        raise SystemExit(f"v {GAME} není account_*.stats; zadejte --account")
    return int(files[-1].stem.split("_")[1])


def log_event(line: bytes) -> tuple[str, int] | None:
    """Událost z řádku console.log: ("join", zápas), ("end", zápas) nebo ("exit", 0) při vypnutí hry."""
    text = line.decode("utf-8", "replace")
    if m := END_RE.search(text):
        return "end", int(m.group(1))
    if m := MATCH_RE.search(text):
        return "join", int(m.group(1))
    return ("exit", 0) if "Source2Shutdown" in text else None


def wait_for_match(stop: threading.Event, after: int = 0) -> tuple[int, int] | None:
    """Vrátí (zápas, pozice v logu). Projde console.log od začátku, takže najde i zápas, který už běží.

    Připojení do pozice `after` (už sledované) se přeskočí; opětovné připojení ke stejnému zápasu se počítá znovu.
    """
    log = GAME / "console.log"
    if not log.exists():
        set_state(status="console.log neexistuje – přidejte do spouštěcích voleb Deadlocku -condebug a hru restartujte")
        while not log.exists():
            if stop.wait(5):
                return None
    set_state(status="čekám na zápas – jakmile se připojíte, najde se sám")
    if log.stat().st_size < after:   # hra log od minula přepsala
        after = 0
    found = None
    with log.open("rb") as f:
        while not stop.is_set():
            start = f.tell()
            line = f.readline()
            if not line.endswith(b"\n"):   # konec souboru (nebo nedopsaný řádek)
                if found:
                    return found
                f.seek(start)
                stop.wait(1)
                if log.stat().st_size < start:
                    f.seek(0)
                    after = 0
                continue
            ev = log_event(line)
            if ev is None:
                continue
            if ev[0] == "join":
                found = (ev[1], f.tell()) if f.tell() > after else None
            elif ev[0] == "exit" or (found and found[0] == ev[1]):
                found = None
    return None


def match_ended(match_id: int, pos: list[int]) -> bool:
    log = GAME / "console.log"
    if not log.exists():
        return False
    with log.open("r", encoding="utf-8", errors="replace") as f:
        f.seek(pos[0] if pos[0] <= log.stat().st_size else 0)
        data = f.read()
        pos[0] = f.tell()
    return any(int(m) == match_id for m in END_RE.findall(data))


MAX_RETRIES = 5   # chyb přenosu bez dat, pak se sledování zápasu vzdá


def follow(a: advisor.Assets, match_id: int, me: int | None, base: dict, start_time: int | None,
           stop: threading.Event, every: float, stall_s: float, watch_log: bool) -> bool:
    """Sleduje zápas do konce. Vrací False, když se přenos nepodařilo rozběhnout (MAX_RETRIES chyb bez dat)."""
    players: dict[int, dict] = {}
    clock: dict = {}
    dmg_hist: dict[int, list[tuple[float, float]]] = {}
    lk = threading.Lock()
    end = threading.Event()

    def on_player(row):
        with lk:
            players[row["account_id"]] = row

    def on_clock(row):
        with lk:
            clock.update({k: v for k, v in row.items() if v is not None})

    conn = {"stop": threading.Event(), "errors": 0, "last_error": None, "error_at": None}

    def on_error(payload):
        with lk:
            conn["last_error"] = str(payload.get("error", payload))[:160]
            conn["error_at"] = time.time()

    def connect():
        conn["stop"].set()
        conn["stop"] = threading.Event()
        for q, cb, lab in ((PLAYER_SQL, on_player, "hráči"), (CLOCK_SQL, on_clock, "hodiny")):
            threading.Thread(target=sse, args=({**base, "query": q}, cb, end, lab, conn["stop"], on_error),
                             daemon=True).start()

    connect()
    set_state(status=f"zápas {match_id}: připojuji přenos (první data do ~2 min)", match_id=match_id, rec=None)
    out = (ROOT / f"data/live/advisor_{match_id}.jsonl").open("a", encoding="utf-8")
    progress = {"tick": None, "at": time.time()}
    short_since = None   # odkdy hra běží s méně než 12 hráči (Street Brawl 4v4)
    log_pos = [(GAME / "console.log").stat().st_size if (GAME / "console.log").exists() else 0]
    try:
        while not stop.is_set() and not end.is_set():
            time.sleep(every)
            if watch_log and match_ended(match_id, log_pos):
                set_state(status=f"zápas {match_id} skončil")
                return True
            with lk:
                ps = [dict(p) for p in players.values()]
                c = dict(clock)
                err, err_at = conn["last_error"], conn["error_at"]
            if err_at and time.time() - err_at > 20:   # chyba přenosu: po 20 s znovu
                conn["errors"] += 1
                with lk:
                    conn["error_at"] = None
                fatal = "never started" in (err or "")   # Valve: opakování vrátí stejný mrtvý přenos
                if (conn["errors"] > MAX_RETRIES or fatal) and not ps:
                    set_state(status=f"zápas {match_id}: přenos se nerozběhl ({err})")
                    return False
                set_state(status=f"zápas {match_id}: chyba přenosu, pokus {conn['errors']}/{MAX_RETRIES}: {err}")
                connect()
                continue
            if len(ps) < 12 or not c.get("game_start"):
                short_since = (short_since or time.time()) if len(ps) == 8 else None
                if short_since and time.time() - short_since > 60:
                    set_state(status=f"zápas {match_id} má jen 8 hráčů (Street Brawl) – poradce umí jen normální "
                                     "hru 6 na 6; další zápas najde sám")
                    if stop.wait(every):
                        break
                    continue
                set_state(status=f"zápas {match_id}: čekám na data přenosu ({len(ps)}/12 hráčů)")
                continue
            tick = max(p["tick"] for p in ps)
            now = time.time()
            if tick != progress["tick"]:
                progress.update(tick=tick, at=now)
            elif now - progress["at"] > stall_s:
                connect()
                progress["at"] = now
                set_state(status=f"zápas {match_id}: přenos stál, připojuji znovu")
                continue
            game_s = (tick - c.get("paused_ticks", 0)) / TICKRATE - c["game_start"]
            if game_s < 30:
                set_state(status=f"zápas {match_id}: hra ještě nezačala")
                continue
            if me is None:
                me = sorted(ps, key=lambda p: p["account_id"])[0]["account_id"]
            if me not in {p["account_id"] for p in ps}:
                set_state(status=f"zápas {match_id}: váš účet v přenosu není (jiný zápas?)")
                continue
            state = []
            for p in ps:
                acc = p["account_id"]
                state.append({"account_id": acc, "team": p["team"], "hero_id": p["hero_id"],
                              "net_worth": p["net_worth"] or 0, "kills": p["kills"] or 0, "deaths": p["deaths"] or 0,
                              "assists": p["assists"] or 0, "level": p["level"] or 0,
                              "hero_damage": p["hero_damage"] or 0,
                              "items": [decode_upgrade(h) for h in p.get("upgrades") or []]})
                h = dmg_hist.setdefault(acc, [])
                if not h or game_s > h[-1][0]:
                    h.append((game_s, float(p["hero_damage"] or 0)))
            d5 = {acc: next((d for g, d in reversed(h) if g <= game_s - 300), 0.0) for acc, h in dmg_hist.items()}
            rec = advisor.recommend(a, state, me, game_s, d5, top_n=OPTS["top_n"], pro_weight=OPTS["pro_weight"])
            delay = now - start_time - game_s if start_time else None
            set_state(status="živě", rec=rec, delay_s=delay, game_s=game_s)
            mine = next(s for s in state if s["account_id"] == me)
            out.write(json.dumps({"wall": now, "game_s": game_s, "my_items": mine["items"],
                                  "win_prob": rec["win_prob"],
                                  "recs": {t: [r["item_id"] for r in v] for t, v in rec["recs"].items()}}) + "\n")
            out.flush()
    finally:
        end.set()
        conn["stop"].set()
        out.close()
    if not stop.is_set():
        set_state(status=f"zápas {match_id}: přenos skončil")
    return True


PAGE = (ROOT / "src/advisor_page.html")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/state"):
            with LOCK:
                body = json.dumps(STATE, default=float).encode()
            ctype = "application/json"
        else:
            body = PAGE.read_bytes()
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    allow_reuse_address = False   # na Windows by jinak šly na stejném portu spustit dva poradci


def exit_with_parent(pid: int) -> None:
    """Skončí, jakmile skončí spouštěč (advisor_service.py), i když ho někdo zabije."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    k.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    handle = k.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if handle:
        k.WaitForSingleObject(handle, 0xFFFFFFFF)
    os._exit(0)


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--match-id", type=int)
    ap.add_argument("--demo", action="store_true", help="cizí běžící zápas z top 200 (test bez vlastní hry)")
    ap.add_argument("--account", type=int, help="váš account id (jinak z account_*.stats)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--parent-pid", type=int, help="spuštěno z advisor_service.py: skončit s tímto procesem")
    ap.add_argument("--every", type=float, default=10.0)
    ap.add_argument("--stall-seconds", type=float, default=45.0)
    ap.add_argument("--once", action="store_true", help="po jednom zápase skončit")
    ap.add_argument("--top-n", type=int, default=6, help="kolik předmětů ukázat v každém tieru")
    ap.add_argument("--pro-weight", type=float, default=1.0,
                    help="váha volby top hráčů v pb za jednotku ln(lift); 0 = vypnout, 2 = dvojnásobná")
    args = ap.parse_args()
    OPTS.update(top_n=args.top_n, pro_weight=args.pro_weight / 100)

    if args.parent_pid:
        threading.Thread(target=exit_with_parent, args=(args.parent_pid,), daemon=True).start()
    try:
        srv = Server((args.host, args.port), Handler)
    except OSError:
        raise SystemExit(f"port {args.port} je obsazený – poradce už nejspíš běží: http://localhost:{args.port}")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    set_state(status="načítám modely")
    a = advisor.load_assets()
    hero_names = a.heroes.name.to_dict()
    with LOCK:
        STATE["hero_names"] = {int(k): v for k, v in hero_names.items()}
    print(f"poradce běží: http://localhost:{args.port}  (telefon ve stejné Wi-Fi: http://{lan_ip()}:{args.port})")
    stop = threading.Event()
    tried: set[int] = set()
    log_pos = 0
    try:
        while not stop.is_set():
            start_time = None
            if args.demo:
                match_id, url, start_time = pick_match(exclude=tried)
                tried.add(match_id)
                base, me, watch = {"broadcast_url": url}, None, False
                print(f"demo: zápas {match_id}, „já“ = první hráč podle účtu")
            else:
                me = args.account or account_id()
                match_id = args.match_id
                if not match_id:
                    found = wait_for_match(stop, log_pos)
                    if found is None:
                        break
                    match_id, log_pos = found
                base, watch = {"match_id": match_id}, not args.match_id
                try:   # jen kvůli zobrazení zpoždění
                    for m in requests.get(f"{API}/v1/matches/active", timeout=30).json():
                        if m["match_id"] == match_id:
                            start_time = m["start_time"]
                except (requests.RequestException, ValueError, KeyError, TypeError) as e:
                    print(f"čas začátku zápasu se nepodařilo zjistit: {e}")
                print(f"zápas {match_id}")
            ok = follow(a, match_id, me, base, start_time, stop, args.every, args.stall_seconds, watch)
            if args.demo and not ok:
                print(f"demo: přenos zápasu {match_id} se nerozběhl, zkouším jiný")
                continue
            if args.once or args.match_id or args.demo:
                break
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.shutdown()


if __name__ == "__main__":
    main()
