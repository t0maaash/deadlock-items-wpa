"""Spouštěč živého poradce: běží nenápadně na pozadí a poradce zapne, až když někdo otevře stránku.

    python scripts/advisor_service.py --install     # spouštět po přihlášení do Windows + zapnout hned
    python scripts/advisor_service.py --uninstall   # zrušit a vypnout
    python scripts/advisor_service.py               # jen teď, v konzoli

Bez běhu na pozadí, jen spolu s hrou – Steam > Deadlock > Vlastnosti > Možnosti spuštění (cesty celé):
    "...\\.venv\\Scripts\\pythonw.exe" "...\\scripts\\advisor_service.py" --game %command% -condebug

Na portu 8765 odpovídá stránkou. Když je otevřená a běží Deadlock, spustí scripts/live_advisor.py (na
127.0.0.1:8764) a předává jeho data. Poradce vypne, když stránku IDLE_S nikdo nečte (rozběhnutý zápas nechá
doběhnout) nebo IDLE_S po vypnutí hry. Sám používá jen standardní knihovnu, takže nečinný skoro nic nestojí.
Log poradce: data/live/advisor_service.log.

Vedle toho si zapisuje vaše zápasy a po dohrání stahuje jejich data (scripts/postgame.py), i když stránka není otevřená. Každý
nový zápas rozebere scripts/analyze_match.py a stránka ho ukáže v záložce Poslední zápas (/matches, /match/<id>).
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "src/advisor_page.html"
LOG = ROOT / "data/live/advisor_service.log"
PY = ROOT / ".venv/Scripts/python.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
PLAN_LOCK = threading.Lock()


def hero_list() -> list[dict]:
    """Hrdinové pro výběr soupeřů a vlastní bilance (data/postgame/personal.json)."""
    try:
        me = json.loads((ROOT / "data/postgame/personal.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        me = {}
    with (ROOT / "data/tags/heroes.csv").open(encoding="utf-8-sig") as f:
        return [{"id": int(r["hero_id"]), "name": r["name"], "mine": me.get("heroes", {}).get(r["hero_id"], [0, 0]),
                 "foe": me.get("foes", {}).get(r["hero_id"], [0, 0, 0, 0])} for r in csv.DictReader(f)]


def plan(query: str) -> tuple[bytes, str, int]:
    """Build proti soupeřům: samostatný proces, aby spouštěč na pozadí nedržel v paměti pandas."""
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    if not re.fullmatch(r"\d{1,3}", q.get("hero", "")) or not all(re.fullmatch(r"(\d{1,3}(,\d{1,3}){0,5})?", q.get(k, "")) for k in ("team", "lane")):
        return json.dumps({"error": "neplatný výběr hrdinů"}).encode(), "application/json", 400
    with PLAN_LOCK:
        try:
            r = subprocess.run([str(PY), str(ROOT / "scripts/plan_build.py"), "--hero", q["hero"], "--team", q.get("team", ""),
                                "--lane", q.get("lane", "")], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                               creationflags=NO_WINDOW | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
            if r.returncode == 0:
                return r.stdout, "application/json", 200
        except (OSError, subprocess.TimeoutExpired):
            pass
    return json.dumps({"error": "build se nepodařilo spočítat"}).encode(), "application/json", 500
POST = ROOT / "data/postgame"
WAIT_SHOWN_S = 3 * 3600   # jak dlouho na stránce psát, že se čeká na data
IDLE_S = 600
PAGE_FRESH_S = 30   # stránka se ptá každých 5 s; po tolika sekundách bez dotazu je zavřená


GAME_EXE = "deadlock.exe"
GAME_CHECK_S = 5
COLLECT_S = 20
GAME_GONE_S = 15      # režim --with-game: tak dlouho po vypnutí hry skončit
GAME_START_S = 600    # ...a tak dlouho čekat, než se hra poprvé objeví (Steam ji může nejdřív aktualizovat)


class ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def game_running() -> bool:
    """Projde seznam procesů přímo přes Windows API; spouštět kvůli tomu tasklist by bylo mnohem dražší."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(2, 0)   # TH32CS_SNAPPROCESS
    if snap == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        e = ProcessEntry(dwSize=ctypes.sizeof(ProcessEntry))
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == GAME_EXE:
                return True
            ok = k.Process32NextW(snap, ctypes.byref(e))
        return False
    finally:
        k.CloseHandle(snap)


def run_game(cmd: list[str]) -> int:
    """Možnosti spuštění ve Steamu: zapne spouštěč na dobu hry a pak hru. Hra se spustí, i když spouštěč selže."""
    try:
        subprocess.Popen([str(PY.with_name("pythonw.exe")), str(pathlib.Path(__file__).resolve()), "--with-game"],
                         cwd=ROOT, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
    return subprocess.call(cmd)


class Service:
    def __init__(self, child_port: int, child_args: list[str], any_time: bool, idle_s: float,
                 with_game: bool = False):
        self.child_port, self.child_args, self.any_time, self.idle_s = child_port, child_args, any_time, idle_s
        self.proc: subprocess.Popen | None = None
        self.last_page = 0.0
        self.last_game = 0.0
        self.retry_at = 0.0
        self.checked = False   # už víme, jestli hra běží?
        self.with_game = with_game
        self.collect_error: str | None = None
        self.analyze_at = 0.0
        self.game_until = time.time() + GAME_START_S
        self.quit = threading.Event()
        self.wake = threading.Event()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def child_state(self) -> dict | None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.child_port}/state", timeout=3) as r:
                return json.load(r)
        except (OSError, ValueError):
            return None

    def start(self) -> None:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("wb") as log:
            self.proc = subprocess.Popen(
                [str(PY), "-u", str(ROOT / "scripts/live_advisor.py"), "--parent-pid", str(os.getpid()),
                 "--host", "127.0.0.1", "--port", str(self.child_port), *self.child_args],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.alive():   # /T: python.exe z .venv je jen obal, vlastní interpret je jeho potomek
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True,
                           creationflags=NO_WINDOW)
            self.proc.wait(10)
        self.proc = None

    def step(self) -> None:
        now = time.time()
        page = now - self.last_page
        if not self.alive() and page > PAGE_FRESH_S:
            return   # nikdo se nedívá: ani nezjišťovat, jestli běží hra
        if self.any_time or game_running():
            self.last_game = now
        self.checked = True
        if self.alive():
            live = (self.child_state() or {}).get("status") == "živě"
            if now - self.last_game > self.idle_s or (page > self.idle_s and not live):
                self.stop()
        elif self.last_game == now and now >= self.retry_at:
            self.retry_at = now + 60   # kdyby poradce padal, nezkoušet to pořád dokola
            if self.proc is not None:
                self.stop()
            self.start()

    def loop(self) -> None:
        while not self.quit.is_set():
            try:
                if self.with_game:
                    if game_running():
                        self.game_until = time.time() + GAME_GONE_S
                    elif time.time() > self.game_until:
                        break
                self.step()
            except Exception as e:  # noqa: BLE001 – spouštěč musí běžet dál
                print(f"spouštěč: {e!r}", flush=True)
            self.wake.wait(GAME_CHECK_S)
            self.wake.clear()
        self.stop()

    def analyze(self) -> None:
        """Rozebere stažené zápasy bez rozboru. Jako samostatný proces, aby spouštěč zůstal malý."""
        todo = {f.name.split(".")[0] for f in (POST / "raw").glob("*.json.gz")}
        todo -= {f.stem for f in (POST / "analysis").glob("*.json")}
        if not todo or time.time() < self.analyze_at:
            return
        self.analyze_at = time.time() + 600   # kdyby rozbor padal, nezkoušet to pořád dokola
        r = subprocess.run([str(PY), str(ROOT / "scripts/analyze_match.py")], cwd=ROOT, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300,
                           creationflags=NO_WINDOW | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
                           env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        if r.returncode:
            raise RuntimeError("rozbor selhal: " + r.stderr.decode("utf-8", "replace").strip()[-400:])
        self.analyze_at = 0.0

    def collect(self) -> None:
        """Vlastní vlákno: stahování může trvat a nesmí zdržovat stránku ani poradce."""
        import postgame   # až tady: chyba v něm nesmí zabránit spuštění hry (--game) ani poradce
        c = postgame.Collector()
        while not self.quit.is_set():
            try:
                c.step()
                self.analyze()
                self.collect_error = None
            except (Exception, SystemExit) as e:  # noqa: BLE001 – spouštěč musí běžet dál
                if repr(e) != self.collect_error:
                    self.collect_error = repr(e)
                    postgame.DIR.mkdir(parents=True, exist_ok=True)
                    with (postgame.DIR / "errors.log").open("a", encoding="utf-8") as f:
                        f.write(f"{time.strftime('%F %T')} {e!r}\n")
            self.quit.wait(COLLECT_S)

    def state(self) -> dict:
        if time.time() - self.last_page > PAGE_FRESH_S:
            self.checked = False
            self.wake.set()   # stránka se právě otevřela
        self.last_page = time.time()
        if self.alive():
            return self.child_state() or {"status": "spouštím poradce (asi 10 s)", "rec": None}
        if self.proc is not None:
            return {"status": f"poradce skončil chybou, za chvíli to zkusím znovu (podrobnosti: {LOG})", "rec": None}
        if not self.checked or time.time() - self.last_game < 10:
            return {"status": "spouštím poradce (asi 10 s)", "rec": None}
        return {"status": "Deadlock neběží – poradce se zapne sám, jakmile spustíte hru", "rec": None}


def match_list() -> dict:
    """Rozebrané zápasy od nejnovějšího a kolik se jich ještě čeká (hraje se / data nedorazila)."""
    done, waiting = [], []
    for f in sorted((POST / "analysis").glob("*.json"), key=lambda f: -int(f.stem)):
        d = json.loads(f.read_text(encoding="utf-8"))
        if "skipped" not in d:
            done.append({k: d[k] for k in ("match_id", "start_time", "hero", "won")})
    have = {f.stem for f in (POST / "analysis").glob("*.json")}
    try:
        known = json.loads((POST / "matches.json").read_text(encoding="utf-8"))["matches"]
    except (OSError, ValueError, KeyError):
        known = {}
    for mid, m in known.items():
        ended = m.get("ended_at") or m.get("joined_at") or 0
        if mid not in have and (m["status"] == "hotovo" or
                                (m["status"] == "čeká na data" and time.time() - ended < WAIT_SHOWN_S)):
            waiting.append({"match_id": int(mid), "ended_at": ended,
                            "status": "počítám rozbor" if m["status"] == "hotovo" else "čekám na data zápasu"})
    playing = any(m["status"] == "hraje se" for m in known.values())
    return {"matches": done, "waiting": sorted(waiting, key=lambda w: -w["match_id"]), "playing": playing}


class Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def make_handler(svc: Service):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, body: bytes, ctype: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/state":
                self.reply(json.dumps(svc.state()).encode(), "application/json")
            elif path == "/matches":
                self.reply(json.dumps(match_list()).encode(), "application/json")
            elif path.startswith("/match/") and path[7:].isdigit() and (POST / f"analysis/{path[7:]}.json").exists():
                self.reply((POST / f"analysis/{path[7:]}.json").read_bytes(), "application/json")
            elif path == "/builds":
                import build_store
                self.reply(json.dumps(build_store.load()).encode(), "application/json")
            elif path == "/heroes":
                self.reply(json.dumps(hero_list()).encode(), "application/json")
            elif path == "/plan" and self.headers.get("X-Advisor"):   # hlavička = ne z cizí stránky (výpočet stojí čas)
                self.reply(*plan(self.path.partition("?")[2]))
            elif path == "/":
                self.reply(PAGE.read_bytes(), "text/html; charset=utf-8")
            else:
                self.reply(b"", "text/plain", 404)

        def do_POST(self):  # noqa: N802
            if self.path == "/quit" and self.client_address[0] == "127.0.0.1" and self.headers.get("X-Advisor"):
                self.reply(b"ok", "text/plain")
                svc.quit.set()
                svc.wake.set()
            elif self.path.startswith("/build/") and self.headers.get("X-Advisor"):   # hlavička = ne z cizí stránky
                self.build_action()
            else:
                self.reply(b"", "text/plain", 403)

        def build_action(self) -> None:
            """POST /build/<hrdina>/<accept|reject|revert>, tělo {"item":…, "alt":…} nebo {"v":…}."""
            import build_store
            try:
                _, _, hero, action = self.path.split("/")
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000)))
                with build_store.Builds() as b:
                    if hero not in b.data or not isinstance(body, dict):
                        raise build_store.BuildError("tenhle build neexistuje")
                    build_store.act(b.data[hero], action, body)
                    out = b.data[hero]
                self.reply(json.dumps(out).encode(), "application/json")
            except build_store.BuildError as e:
                self.reply(json.dumps({"error": str(e)}).encode(), "application/json", 409)
            except (ValueError, OSError):
                self.reply(json.dumps({"error": "požadavek se nepodařilo zpracovat"}).encode(), "application/json", 400)

        def log_message(self, *args):
            pass

    return Handler


def ps(script: str) -> str:
    r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, check=True)
    return r.stdout.strip()


LNK = "$l = Join-Path ([Environment]::GetFolderPath('Startup')) 'Deadlock poradce.lnk'; "


def quit_running(port: int) -> bool:
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/quit", method="POST",
                                                      headers={"X-Advisor": "1"}), timeout=5).close()
    except OSError:
        return False
    time.sleep(3)
    return True


def install(port: int) -> None:
    pyw, me = PY.with_name("pythonw.exe"), pathlib.Path(__file__).resolve()
    q = lambda s: str(s).replace("'", "''")  # noqa: E731
    ps(LNK + f"$s = (New-Object -ComObject WScript.Shell).CreateShortcut($l); $s.TargetPath = '{q(pyw)}'; "
             f"$s.Arguments = '\"{q(me)}\"'; $s.WorkingDirectory = '{q(ROOT)}'; $s.Save()")
    quit_running(port)
    subprocess.Popen([str(pyw), str(me)], cwd=ROOT, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(20):
        time.sleep(0.5)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).close()
            print(f"hotovo: spouštěč běží a zapne se po každém přihlášení. Stránka: http://localhost:{port}")
            return
        except OSError:
            pass
    raise SystemExit(f"spouštěč se nerozběhl – je port {port} volný? (běží live_advisor.py v konzoli?)")


def main() -> None:
    if sys.argv[1:2] == ["--game"]:   # zbytek je příkaz hry, argparse do něj nesmí sahat
        sys.exit(run_game(sys.argv[2:]))
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--child-port", type=int, default=8764)
    ap.add_argument("--idle", type=float, default=IDLE_S, help="po kolika s bez stránky poradce vypnout")
    ap.add_argument("--any-time", action="store_true", help="test: nečekat na spuštěný Deadlock")
    ap.add_argument("--with-game", action="store_true", help="skončit po vypnutí hry (používá --game)")
    ap.add_argument("--no-collect", action="store_true", help="nestahovat data vlastních zápasů")
    ap.add_argument("child_args", nargs="*", help="za -- volby pro live_advisor.py, např. -- --top-n 8")
    args = ap.parse_args()
    if sys.stdout is None:   # pythonw nemá konzoli
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    sys.path.insert(0, str(ROOT / "scripts"))
    if args.install:
        return install(args.port)
    if args.uninstall:
        ps(LNK + "if (Test-Path $l) { Remove-Item $l }")
        print("zrušeno" + (", spouštěč vypnut" if quit_running(args.port) else ""))
        return
    svc = Service(args.child_port, args.child_args, args.any_time, args.idle, args.with_game)
    tries = 2 * GAME_GONE_S if args.with_game else 1   # po rychlém restartu hry může předchozí spouštěč teprve končit
    for i in range(tries):
        try:
            srv = Server(("0.0.0.0", args.port), make_handler(svc))
            break
        except OSError:
            if i == tries - 1:
                raise SystemExit(f"port {args.port} je obsazený – spouštěč nebo poradce už běží")
            time.sleep(1)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if not args.no_collect:
        threading.Thread(target=svc.collect, daemon=True).start()
    print(f"spouštěč běží: http://localhost:{args.port}", flush=True)
    try:
        svc.loop()
    except KeyboardInterrupt:
        svc.stop()


if __name__ == "__main__":
    main()
