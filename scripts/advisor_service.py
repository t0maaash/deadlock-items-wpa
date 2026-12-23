"""Spouštěč živého poradce: běží nenápadně na pozadí a poradce zapne, až když někdo otevře stránku.

    python scripts/advisor_service.py --install     # spouštět po přihlášení do Windows + zapnout hned
    python scripts/advisor_service.py --uninstall   # zrušit a vypnout
    python scripts/advisor_service.py               # jen teď, v konzoli

Na portu 8765 odpovídá stránkou. Když je otevřená a běží Deadlock, spustí scripts/live_advisor.py (na
127.0.0.1:8764) a předává jeho data. Poradce vypne, když stránku IDLE_S nikdo nečte (rozběhnutý zápas nechá
doběhnout) nebo IDLE_S po vypnutí hry. Sám používá jen standardní knihovnu, takže nečinný skoro nic nestojí.
Log poradce: data/live/advisor_service.log.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "src/advisor_page.html"
LOG = ROOT / "data/live/advisor_service.log"
PY = ROOT / ".venv/Scripts/python.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
IDLE_S = 600
PAGE_FRESH_S = 30   # stránka se ptá každých 5 s; po tolika sekundách bez dotazu je zavřená


def game_running() -> bool:
    r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq deadlock.exe", "/NH"], capture_output=True,
                       creationflags=NO_WINDOW)
    return b"deadlock.exe" in r.stdout.lower()


class Service:
    def __init__(self, child_port: int, child_args: list[str], any_time: bool, idle_s: float):
        self.child_port, self.child_args, self.any_time, self.idle_s = child_port, child_args, any_time, idle_s
        self.proc: subprocess.Popen | None = None
        self.last_page = 0.0
        self.last_game = 0.0
        self.retry_at = 0.0
        self.checked = False   # už víme, jestli hra běží?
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
                self.step()
            except Exception as e:  # noqa: BLE001 – spouštěč musí běžet dál
                print(f"spouštěč: {e!r}", flush=True)
            self.wake.wait(5)
            self.wake.clear()
        self.stop()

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
            elif path == "/":
                self.reply(PAGE.read_bytes(), "text/html; charset=utf-8")
            else:
                self.reply(b"", "text/plain", 404)

        def do_POST(self):  # noqa: N802
            if self.path == "/quit" and self.client_address[0] == "127.0.0.1" and self.headers.get("X-Advisor"):
                self.reply(b"ok", "text/plain")
                svc.quit.set()
                svc.wake.set()
            else:
                self.reply(b"", "text/plain", 403)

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
    ap = argparse.ArgumentParser()
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--child-port", type=int, default=8764)
    ap.add_argument("--idle", type=float, default=IDLE_S, help="po kolika s bez stránky poradce vypnout")
    ap.add_argument("--any-time", action="store_true", help="test: nečekat na spuštěný Deadlock")
    ap.add_argument("child_args", nargs="*", help="za -- volby pro live_advisor.py, např. -- --top-n 8")
    args = ap.parse_args()
    if sys.stdout is None:   # pythonw nemá konzoli
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    if args.install:
        return install(args.port)
    if args.uninstall:
        ps(LNK + "if (Test-Path $l) { Remove-Item $l }")
        print("zrušeno" + (", spouštěč vypnut" if quit_running(args.port) else ""))
        return
    svc = Service(args.child_port, args.child_args, args.any_time, args.idle)
    try:
        srv = Server(("0.0.0.0", args.port), make_handler(svc))
    except OSError:
        raise SystemExit(f"port {args.port} je obsazený – spouštěč nebo poradce už běží")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"spouštěč běží: http://localhost:{args.port}", flush=True)
    try:
        svc.loop()
    except KeyboardInterrupt:
        svc.stop()


if __name__ == "__main__":
    main()
