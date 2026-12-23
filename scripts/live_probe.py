"""Fáze 0 živého poradce: ověření živého přenosu zápasu přes deadlock-api.

Otevře SSE stream /v1/matches/demo/live/query nad přenosem jednoho zápasu, průběžně drží
poslední stav všech hráčů (hrdina, tým, net worth, K/D/A, předměty) a měří zpoždění přenosu
oproti skutečnému času.

Použití:
  python scripts/live_probe.py                    # vybere běžící zápas z /v1/matches/active s živým přenosem
  python scripts/live_probe.py --match-id 123     # konkrétní zápas (spotřebuje 1 ze 6 sledování za hodinu, pokud ještě není v cache)
  python scripts/live_probe.py --broadcast-url URL

Výstup: data/live/<match_id>.jsonl (snímky stavu) a souhrn na konci.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import threading
import time

import requests

API = "https://api.deadlock-api.com"
TEAM = {2: "Amber", 3: "Sapphire"}  # v přenosu; v data lake je Team0 = Amber (2), Team1 = Sapphire (3)

PLAYER_SQL = """
SELECT tick,
       "m_unEconAccountID" AS account_id,
       "m_iTeamNum" AS team,
       "m_nOriginalLaneAssignment" AS lane,
       "m_PlayerDataGlobal__m_nHeroID" AS hero_id,
       "m_PlayerDataGlobal__m_iGoldNetWorth" AS net_worth,
       "m_PlayerDataGlobal__m_iGold" AS souls,
       "m_PlayerDataGlobal__m_iPlayerKills" AS kills,
       "m_PlayerDataGlobal__m_iDeaths" AS deaths,
       "m_PlayerDataGlobal__m_iPlayerAssists" AS assists,
       "m_PlayerDataGlobal__m_iLevel" AS level,
       "m_PlayerDataGlobal__m_iHeroDamage" AS hero_damage,
       "m_PlayerDataGlobal__m_iHeroHealing" AS hero_healing,
       "m_PlayerDataGlobal__m_vecUpgrades" AS upgrades
FROM CCitadelPlayerController
WHERE "m_PlayerDataGlobal__m_nHeroID" > 0
"""

CLOCK_SQL = """
SELECT tick,
       "m_pGameRules__m_flGameStartTime" AS game_start,
       "m_pGameRules__m_nTotalPausedTicks" AS paused_ticks,
       "m_pGameRules__m_eGameState" AS game_state,
       "m_pGameRules__m_iWinningTeam" AS winning_team
FROM CCitadelGameRulesProxy
"""

TICKRATE = 64  # ověřeno: /sync přenosu hlásí tps 64 a na živém okraji je zpoždění s 64 stabilní


def item_names() -> dict[int, dict]:
    items = requests.get(f"{API}/v1/assets/items", timeout=30).json()
    return {i["id"]: i for i in items}


def decode_upgrade(h: str) -> int:
    """Položka m_vecUpgrades je hex 8 bajtů: prvních 4 LE = id předmětu (jako v /v1/assets/items)."""
    return int.from_bytes(bytes.fromhex(h)[:4], "little")


def sse(params: dict, on_row, stop: threading.Event, label: str, conn_stop: threading.Event | None = None,
        on_error=None):
    """stop = konec celého sledování (přenos skončil / chyba); conn_stop = zahodit jen toto spojení.
    on_error(payload) – pokud je zadán, chyba přenosu nekončí sledování, rozhodne volající (nové připojení)."""
    conn_stop = conn_stop or threading.Event()
    try:
        r = requests.get(f"{API}/v1/matches/demo/live/query", params=params, stream=True, timeout=(15, 60))
    except requests.RequestException as e:
        print(f"[{label}] spojení selhalo: {e}")
        if on_error:
            on_error({"error": str(e)})
        return
    with r:
        if r.status_code != 200:
            print(f"[{label}] HTTP {r.status_code}: {r.text[:200]}")
            if on_error:
                on_error({"status": r.status_code, "error": r.text[:200]})
            return
        event = None
        try:
            lines = r.iter_lines(decode_unicode=True)
            for raw in lines:
                if stop.is_set() or conn_stop.is_set():
                    return
                if not raw:
                    continue
                if raw.startswith("event:"):
                    event = raw[6:].strip()
                elif raw.startswith("data:"):
                    payload = json.loads(raw[5:])
                    if event in (None, "message", "row"):
                        on_row(payload)
                    elif event == "error":
                        print(f"[{label}] chyba: {payload}")
                        if on_error:
                            on_error(payload)
                        elif payload.get("status") not in (409, 429):
                            stop.set()
                        return
                    elif event == "end":
                        print(f"[{label}] přenos skončil")
                        stop.set()
                        return
                    event = None
        except requests.RequestException as e:
            print(f"[{label}] spojení přerušeno: {e}")
    return


def pick_match(exclude: set[int] | None = None) -> tuple[int, str, int | None]:
    urls = {u["match_id"]: u["broadcast_url"] for u in requests.get(f"{API}/v1/matches/live/urls", timeout=30).json()}
    active = requests.get(f"{API}/v1/matches/active", timeout=30).json()
    both = [m for m in active if m["match_id"] in urls and m["match_id"] not in (exclude or set())
            and m.get("game_mode", 1) == 1]   # jen normální 6v6, ne Street Brawl
    # nejčerstvější první, ať je na živém okraji; část přenosů Valve nikdy nespustí (/sync vrací 404)
    for m in sorted(both, key=lambda m: -m["start_time"]):
        if broadcast_alive(urls[m["match_id"]]):
            return m["match_id"], urls[m["match_id"]], m["start_time"]
    raise SystemExit("žádný zápas z /active nemá běžící přenos v /live/urls; zadej --match-id")


def broadcast_alive(url: str) -> bool:
    try:
        return requests.get(url.rstrip("/") + "/sync", timeout=10).status_code == 200
    except requests.RequestException:
        return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--match-id", type=int)
    ap.add_argument("--broadcast-url")
    ap.add_argument("--start-time", type=int, help="unix čas začátku zápasu (jinak z /v1/matches/active)")
    ap.add_argument("--seconds", type=int, default=240, help="jak dlouho poslouchat")
    ap.add_argument("--snapshot-every", type=float, default=10.0)
    ap.add_argument("--stall-seconds", type=float, default=45.0, help="po kolika s bez nových ticků se připojit znovu")
    args = ap.parse_args()

    start_time = args.start_time
    if args.broadcast_url:
        match_id, base = args.match_id or 0, {"broadcast_url": args.broadcast_url}
    elif args.match_id:
        match_id, base = args.match_id, {"match_id": args.match_id}
    else:
        match_id, url, start_time = pick_match()
        base = {"broadcast_url": url}
    if start_time is None and match_id:
        for m in requests.get(f"{API}/v1/matches/active", timeout=30).json():
            if m["match_id"] == match_id:
                start_time = m["start_time"]
    print(f"zápas {match_id}, start {start_time}, zdroj {base}")

    items = item_names()
    players: dict[int, dict] = {}
    clock: dict = {}
    first_arrival: dict[str, float] = {}
    edge: list[tuple[float, int]] = []  # (wall, tick) po dosažení živého okraje
    lock = threading.Lock()
    stop = threading.Event()
    n_rows = {"players": 0, "clock": 0}

    def on_player(row):
        with lock:
            n_rows["players"] += 1
            first_arrival.setdefault("players", time.time())
            players[row["account_id"]] = row

    def on_clock(row):
        with lock:
            n_rows["clock"] += 1
            first_arrival.setdefault("clock", time.time())
            clock.update({k: v for k, v in row.items() if v is not None})

    conn = {"stop": threading.Event(), "n": 0}

    def connect():
        conn["stop"].set()  # zahodit předchozí spojení
        conn["stop"] = threading.Event()
        conn["n"] += 1
        for q, cb, lab in ((PLAYER_SQL, on_player, "hráči"), (CLOCK_SQL, on_clock, "hodiny")):
            threading.Thread(target=sse, args=({**base, "query": q}, cb, stop, lab, conn["stop"]), daemon=True).start()

    t0 = time.time()
    connect()
    progress = {"tick": None, "at": t0}

    out_dir = pathlib.Path("data/live")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = (out_dir / f"{match_id}.jsonl").open("a", encoding="utf-8")
    delays = []
    last_tick = None
    try:
        while time.time() - t0 < args.seconds and not stop.is_set():
            time.sleep(args.snapshot_every)
            now = time.time()
            with lock:
                snap_players = [dict(p) for p in players.values()]
                c = dict(clock)
            if not snap_players or "tick" not in c:
                print(f"{now - t0:5.0f}s  čekám na data (řádků: {n_rows})")
                continue
            tick = max(p["tick"] for p in snap_players + [c])
            if tick != progress["tick"]:
                progress.update(tick=tick, at=now)
            elif now - progress["at"] > args.stall_seconds:
                print(f"{now - t0:5.0f}s  tick {tick} stojí {now - progress['at']:.0f} s → nové připojení #{conn['n'] + 1}")
                connect()
                progress["at"] = now
                last_tick = None
                continue
            game_s = None
            if c.get("game_start"):
                game_s = (tick - c.get("paused_ticks", 0)) / TICKRATE - c["game_start"]
            # živý okraj: tick roste zhruba reálným tempem (při dohánění roste mnohem rychleji)
            if last_tick is not None:
                rate = (tick - last_tick) / args.snapshot_every
                if 0 < rate < TICKRATE * 1.5:
                    edge.append((now, tick))
                    if start_time and game_s is not None:
                        delays.append(now - start_time - game_s)
            last_tick = tick
            teams = {}
            for p in snap_players:
                teams.setdefault(p["team"], 0)
                teams[p["team"]] += p["net_worth"] or 0
            lead = max(snap_players, key=lambda p: p["net_worth"] or 0)
            gs = f"{game_s / 60:5.1f} min" if game_s is not None else "   ?   "
            print(
                f"{now - t0:5.0f}s  tick {tick:>7}  hra {gs}  NW "
                + " vs ".join(f"{TEAM.get(t, t)} {v:,}" for t, v in sorted(teams.items()))
                + f"  | nejbohatší: hrdina {lead['hero_id']} ({lead['net_worth']:,})"
                + (f"  | zpoždění ~{delays[-1]:.0f} s" if delays else "")
            )
            rec = {
                "wall": now, "tick": tick, "game_s": game_s, "clock": c,
                "players": [
                    {**{k: v for k, v in p.items() if k != "upgrades"},
                     "items": [decode_upgrade(h) for h in p.get("upgrades") or []]}
                    for p in snap_players
                ],
            }
            out.write(json.dumps(rec) + "\n")
    finally:
        stop.set()
        out.close()

    # souhrn
    print("\n=== souhrn ===")
    print(f"připojení: {conn['n']}, řádků: {n_rows}, první data za {min(first_arrival.values(), default=t0) - t0:.1f} s")
    if len(edge) >= 2:
        (w0, k0), (w1, k1) = edge[0], edge[-1]
        if w1 > w0:
            print(f"tempo ticků na živém okraji: {(k1 - k0) / (w1 - w0):.1f} /s (předpoklad {TICKRATE})")
    if delays:
        delays.sort()
        print(f"zpoždění přenosu (teď − start − herní čas): medián {delays[len(delays) // 2]:.0f} s, "
              f"rozsah {delays[0]:.0f}–{delays[-1]:.0f} s (n={len(delays)})")
    unknown = set()
    with lock:
        final = list(players.values())
    for p in sorted(final, key=lambda p: (p["team"], -(p["net_worth"] or 0))):
        ids = [decode_upgrade(h) for h in p.get("upgrades") or []]
        unknown |= {i for i in ids if i not in items}
        names = [items[i]["name"] for i in ids if i in items]
        print(f"{TEAM.get(p['team'], p['team']):8} hrdina {p['hero_id']:>3}  NW {p['net_worth']:>6,}  "
              f"{p['kills']}/{p['deaths']}/{p['assists']}  {', '.join(names)}")
    print(f"neznámá id předmětů: {sorted(unknown) or 'žádná'}")


if __name__ == "__main__":
    main()
