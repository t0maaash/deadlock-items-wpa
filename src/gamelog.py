"""Co se dá zjistit z místních souborů hry: číslo účtu a události zápasů z console.log. Jen standardní knihovna."""
from __future__ import annotations

import pathlib
import re
import time

GAME = pathlib.Path(r"C:\Program Files (x86)\Steam\steamapps\common\Deadlock\game\citadel")
# „match_id=“ je při prvním připojení, „created“ i po restartu hry uprostřed zápasu (tehdy match_id= chybí)
MATCH_RE = re.compile(r"(?:match_id=|Lobby \d+ for Match )(\d+)(?! destroyed)\b")
END_RE = re.compile(r"Lobby \d+ for Match (\d+) destroyed")
TIME_RE = re.compile(r"(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d) ")


def account_id() -> int:
    files = sorted(GAME.glob("account_*.stats"), key=lambda p: p.stat().st_mtime)
    if not files:
        raise SystemExit(f"v {GAME} není account_*.stats; zadejte --account")
    return int(files[-1].stem.split("_")[1])


def log_event(line: bytes) -> tuple[str, int] | None:
    """Událost z řádku console.log: ("join", zápas), ("end", zápas) nebo ("exit", 0) při vypnutí hry. Zápas 0 se přeskočí."""
    text = line.decode("utf-8", "replace")
    for kind, regex in (("end", END_RE), ("join", MATCH_RE)):
        if m := regex.search(text):
            return (kind, int(m.group(1))) if int(m.group(1)) else None
    return ("exit", 0) if "Source2Shutdown" in text else None


def line_time(line: bytes, now: float) -> float | None:
    """Čas řádku. Log neuvádí rok, takže se bere poslední takové datum, které není v budoucnosti."""
    m = TIME_RE.match(line[:20].decode("ascii", "replace"))
    if not m:
        return None
    mon, day, h, mi, s = map(int, m.groups())
    year = time.localtime(now).tm_year
    for y in (year, year - 1):
        try:
            t = time.mktime((y, mon, day, h, mi, s, 0, 0, -1))
        except (ValueError, OverflowError):
            continue
        if t <= now + 86400:
            return t
    return None
