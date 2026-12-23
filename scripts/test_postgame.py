"""Testy scripts/postgame.py bez sítě a bez hry: python scripts/test_postgame.py"""
import json
import pathlib
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import postgame as pg  # noqa: E402

ME = 42
NOW = time.time()


def line(ago_s: float, text: str) -> str:
    return time.strftime("%m/%d %H:%M:%S ", time.localtime(NOW - ago_s)) + text + "\n"


def join(ago, mid): return line(ago, f"[SteamNetSockets] ticket vport -1. match_id={mid}")  # noqa: E704
def ended(ago, mid): return line(ago, f"Lobby 1 for Match {mid} destroyed")  # noqa: E704


def body(me=ME, mode=1, ago=600):
    return json.dumps({"match_info": {"start_time": NOW - ago - 1800, "duration_s": 1800, "game_mode": mode,
                                      "match_mode": 1, "winning_team": 0,
                                      "players": [{"account_id": me, "hero_id": 1, "team": 0}]},
                       "hero_build_ids": {str(me): 7}}).encode()


def status(st): return {k: v["status"] for k, v in st.matches.items()}  # noqa: E704


def fresh():
    d = pathlib.Path(tempfile.mkdtemp())
    return d, d / "console.log"


def test_log():
    d, log = fresh()
    r = pg.LogReader(log)
    with pg.Store(d) as st:
        pg.scan_log(st, r, NOW)   # log neexistuje
        log.write_text(line(4000, "start") + join(3000, 1) + "nedopsaný řádek match_id=9")
        pg.scan_log(st, r, NOW)
        assert status(st) == {"1": "hraje se"}
        log.write_text(line(4000, "start") + join(3000, 1) + ended(900, 1) + join(600, 2))
        pg.scan_log(st, r, NOW)
        assert status(st) == {"1": "čeká na data", "2": "hraje se"}
        assert abs(st.matches["1"]["ended_at"] - (NOW - 900)) < 2
        pg.scan_log(st, pg.LogReader(log), NOW)   # nový spouštěč čte log znovu od začátku
        assert status(st) == {"1": "čeká na data", "2": "hraje se"}
        with log.open("a") as f:
            f.write(line(500, "Source2Shutdown") + join(300, 2))   # pád hry a návrat do zápasu
        pg.scan_log(st, r, NOW)
        assert status(st)["2"] == "hraje se"
        log.write_text(line(200, "novy start") + join(100, 3))   # hra log přepsala
        pg.scan_log(st, r, NOW)
        assert status(st) == {"1": "čeká na data", "2": "čeká na data", "3": "hraje se"}
        pg.scan_log(st, r, NOW + pg.STALE_S + 200)   # konec v logu chybí
        assert status(st)["3"] == "čeká na data"


def test_restart():
    """Restart hry uprostřed zápasu: nový log má jen „Lobby … created“."""
    import threading

    import live_advisor
    assert pg.gamelog.log_event(b"Lobby 5 for Match 77 created") == ("join", 77)
    assert pg.gamelog.log_event(b"Lobby 5 for Match 77 destroyed") == ("end", 77)
    d, log = fresh()
    r = pg.LogReader(log)
    live_advisor.GAME = d
    with pg.Store(d) as st:
        log.write_text(line(4000, "start") + join(900, 7) + line(800, "Source2Shutdown"))
        pg.scan_log(st, r, NOW)
        log.write_text(line(700, "novy start") + line(690, "Lobby 1 for Match 7 created"))
        pg.scan_log(st, r, NOW)
        assert status(st) == {"7": "hraje se"}
        stop = threading.Event()
        threading.Timer(3, stop.set).start()
        assert (live_advisor.wait_for_match(stop) or [None])[0] == 7
        with log.open("a") as f:
            f.write(ended(100, 7))
        pg.scan_log(st, r, NOW)
        assert status(st) == {"7": "čeká na data"}


def test_fetch():
    d, _ = fresh()
    calls = []

    def api(answers):
        def get(mid, steam):
            calls.append((mid, steam))
            return answers.pop(0)
        return get

    with pg.Store(d) as st:
        pg.finish(pg.add(st, 1), NOW - 60)
        pg.fetch_due(st, ME, NOW, get=api([(404, b"nic")]))
        m = st.matches["1"]
        assert calls == [("1", False)] and m["next_try"] == NOW + 60   # čerstvý zápas: Steam se ještě nezkouší
        pg.fetch_due(st, ME, NOW + 10, get=api([]))   # není na řadě
        pg.fetch_due(st, ME, NOW + 600, get=api([(404, b"salts"), (404, b"salts")]))
        assert calls[-1] == ("1", True) and m["steam_tries"] == 1
        pg.finish(pg.add(st, 2), NOW - 600)
        pg.fetch_due(st, ME, NOW + 700, get=api([(404, b"salts"), (404, b"salts"), (404, b"salts")]))   # 2. dotaz
        assert sum(s for _, s in calls) == 2
        pg.finish(pg.add(st, 4, joined_at=NOW - 2000), NOW - 600)
        pg.fetch_due(st, ME, NOW + 800, get=lambda mid, s: calls.append((mid, s)) or (404, b"salts"))
        assert sum(s for _, s in calls) == 2   # limit 2 za hodinu je společný
        n = len(calls)
        pg.fetch_due(st, ME, NOW + 5000, retry=True, get=lambda mid, s: calls.append((mid, s)) or (404, b"metadata"))
        assert not any(s for _, s in calls[n:])   # Steam už odpověděl, jen chybí soubor
        del st.matches["4"]
        pg.finish(pg.add(st, 5, joined_at=NOW - 720), NOW - 600)
        n = len(calls)
        pg.fetch_due(st, ME, NOW + 5000, retry=True, get=lambda mid, s: calls.append((mid, s)) or (404, b"salts"))
        assert ("5", True) not in calls[n:]       # dvouminutová zrušená hra
        del st.matches["5"]
        pg.fetch_due(st, ME, NOW + 1e4, get=api([(200, b"{}"), (200, body())]))   # poškozená data nesmí shodit běh
        assert status(st) == {"2": "čeká na data", "1": "hotovo"} and m["won"] and m["build_id"] == 7
        assert json.loads(pg.gzip.decompress(st.raw("1").read_bytes()))["match_info"]
        pg.finish(pg.add(st, 3), NOW)
        pg.fetch_due(st, 99, NOW + 1e4, get=api([(200, body())]))
        assert status(st)["3"] == "cizí zápas" and not st.raw("3").exists()
        pg.fetch_due(st, ME, NOW + 15 * 86400, get=api([(0, b"offline"), (404, b"")]))
        assert status(st)["2"] in ("chybí", "čeká na data")
        pg.fetch_due(st, ME, NOW + 16 * 86400, get=lambda *a: (404, b""))
        assert status(st)["2"] == "chybí"
        pg.fetch_due(st, ME, NOW + 16 * 86400, retry=True, get=api([(200, body())]))
        assert status(st)["2"] == "hotovo"
    with pg.Store(d) as st:   # uložilo se
        assert status(st) == {"1": "hotovo", "2": "hotovo", "3": "cizí zápas"}
        try:
            with pg.Store(d):
                raise AssertionError("zámek nefunguje")
        except pg.Busy:
            pass


for t in (test_log, test_restart, test_fetch):
    t()
    print(t.__name__, "OK")
