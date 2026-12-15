"""Fáze 0: jak zjistit match_id vlastního právě hraného zápasu.

Spusťte během hry (ideálně už ve frontě nebo ve výběru hrdinů) a nechte běžet do konce zápasu:
  python scripts/live_find_match.py

Každých 5 s zkouší tři zdroje a vypíše, co našel:
  A) console.log hry: vznikne jen se spouštěcí volbou Steamu `-condebug` (Deadlock → Vlastnosti →
     Spouštěcí volby). Hledá řádky se slovy match/lobby a čísla v rozsahu současných match_id.
  B) lokální cache hry cache_<účet>.soc (protobuf): hledá čísla v rozsahu současných match_id.
  C) /v1/matches/active (jen top 200 zápasů): stáhne celý seznam a filtruje lokálně podle účtu.

Číslo účtu se čte z názvu lokálního souboru account_<id>.stats a nikam se neposílá.
Výsledek se loguje do data/live/find_match.log.
"""
from __future__ import annotations

import pathlib
import re
import time

import requests

API = "https://api.deadlock-api.com"
GAME = pathlib.Path(r"C:\Program Files (x86)\Steam\steamapps\common\Deadlock\game\citadel")
LOG = pathlib.Path("data/live/find_match.log")


def account_id() -> int:
    files = sorted(GAME.glob("account_*.stats"), key=lambda p: p.stat().st_mtime)
    if not files:
        raise SystemExit(f"v {GAME} není account_*.stats")
    return int(files[-1].stem.split("_")[1])


def varints(b: bytes):
    """Všechna čísla zakódovaná jako protobuf varint na libovolném offsetu (hrubé, ale stačí na hledání)."""
    for i in range(len(b)):
        r = s = 0
        for j in range(i, min(i + 10, len(b))):
            x = b[j]
            r |= (x & 0x7F) << s
            s += 7
            if x < 0x80:
                yield r
                break


def current_range() -> tuple[int, int]:
    ids = [u["match_id"] for u in requests.get(f"{API}/v1/matches/live/urls", timeout=30).json()]
    hi = max(ids)
    return hi - 2_000_000, hi + 2_000_000


def log(msg: str):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> None:
    acc = account_id()
    lo, hi = current_range()
    log(f"hledám match_id v rozsahu {lo:,}–{hi:,}; console.log {'existuje' if (GAME / 'console.log').exists() else 'NEEXISTUJE (chybí -condebug)'}")
    seen: set[str] = set()
    console_pos = 0
    soc_mtime = 0.0
    while True:
        # A) console.log
        con = GAME / "console.log"
        if con.exists():
            with con.open("rb") as f:
                if con.stat().st_size < console_pos:
                    console_pos = 0
                f.seek(console_pos)
                chunk = f.read().decode("utf-8", "replace")
                console_pos = f.tell()
            for line in chunk.splitlines():
                nums = [int(n) for n in re.findall(r"\b\d{8,11}\b", line)]
                if re.search(r"match|lobby|spectat|broadcast", line, re.I) or any(lo <= n <= hi for n in nums):
                    key = "A:" + line.strip()
                    if key not in seen:
                        seen.add(key)
                        log(f"A console.log: {line.strip()[:300]}")
        # B) cache .soc
        soc = GAME / f"cache_{acc}.soc"
        if soc.exists() and soc.stat().st_mtime != soc_mtime:
            soc_mtime = soc.stat().st_mtime
            cands = sorted({v for v in varints(soc.read_bytes()) if lo <= v <= hi})
            log(f"B cache .soc změněna, kandidáti match_id: {cands or 'žádní'}")
        # C) /active
        try:
            for m in requests.get(f"{API}/v1/matches/active", timeout=30).json():
                if any(p.get("account_id") == acc for p in m.get("players", [])):
                    key = f"C:{m['match_id']}"
                    if key not in seen:
                        seen.add(key)
                        log(f"C /active: match_id {m['match_id']} (start {m['start_time']})")
        except requests.RequestException as e:
            log(f"C chyba: {e}")
        time.sleep(5)


if __name__ == "__main__":
    main()
