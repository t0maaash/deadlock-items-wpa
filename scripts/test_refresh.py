"""Testy denní aktualizace, rozhodování o obnově modelů a jejich předání: python scripts/test_refresh.py"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types

import duckdb
import joblib
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import advisor  # noqa: E402
import build_states  # noqa: E402
import lake  # noqa: E402
import refresh_models as rm  # noqa: E402
import update_pipeline as up  # noqa: E402


def test_reason():
    ok = {"window": 1, "matches": 100}
    assert rm.reason({}, 1, 100, True) == "první obnova"
    assert rm.reason(ok, 1, 900, True) is None
    assert rm.reason(ok, 1, 100, False) == "jiná sada předmětů"
    assert rm.reason(ok, 2, 100, True) == "nový patch"
    no = ok | {"rejected": {"window": 2, "matches": 100}}   # neprošlo: znovu až s o 20 % víc zápasy nebo dalším patchem
    assert rm.reason(no, 2, 110, False) is None and rm.reason(no, 2, 120, True) and rm.reason(no, 3, 50, True)


def test_verdict():
    good = {"sklon": 1.0, "sklon_se": .3, "rozdil_pb": -.1, "rozdil_se": .1, "logloss": .6, "logloss_soucasny": .6}
    nan = float("nan")
    assert not rm.verdict(good)
    for bad in ({"sklon": .5}, {"sklon": nan}, {"rozdil_pb": -.3}, {"rozdil_pb": nan}, {"logloss": .61}, {"logloss": nan}):
        assert len(rm.verdict(good | bad)) == 1, bad


def test_hand_over():
    d = pathlib.Path(tempfile.mkdtemp())
    root, stage = d / "root", d / "stage"
    for base, txt in ((root, "stare"), (stage, "nove")):
        for f in rm.FILES:
            (base / f).parent.mkdir(parents=True, exist_ok=True)
            (base / f).write_text(txt)

    def now():
        return {(root / f).read_text() for f in rm.FILES}
    real, n = os.replace, []

    def broken(a, b):
        n.append(b)
        if len(n) == 4:
            raise OSError("soubor je otevřený")
        real(a, b)
    os.replace = broken
    try:
        rm.hand_over(root, stage)
        raise AssertionError
    except OSError:
        assert now() == {"stare"} and not list(root.rglob("*.new"))   # napůl vyměněné modely nesmí zůstat
    finally:
        os.replace = real
    rm.hand_over(root, stage)
    assert now() == {"nove"} and {p.read_text() for p in (root / "data/models/previous").iterdir()} == {"stare"}


def test_pipeline():
    """Selhání obnovy nezastaví aktualizaci; bez nových dat a modelů se buildy zbytečně nepřepočítají."""
    d = pathlib.Path(tempfile.mkdtemp())
    model = d / "data/models/context_hgb.joblib"
    model.parent.mkdir(parents=True)
    (d / "data/postgame/raw").mkdir(parents=True)
    model.write_text("a")
    calls, mode = [], {"m": "nic"}

    def run(_, script, *args):
        calls.append(script.split("/")[-1])
        if "refresh" in script and mode["m"] == "chyba":
            raise SystemExit("selhalo")
        if "refresh" in script and mode["m"] == "obnova":
            os.utime(model, (1, 1))
        if mode["m"] == "chyba" and ("matchups" in script or "own_history" in script):
            raise SystemExit("selhalo")
    up.ROOT, up.run, up.log = d, run, lambda m: None
    up.update_own(new_data=False)
    assert calls == ["refresh_models.py"]
    last = ["build_postgame_ref.py", "analyze_match.py"]
    mu = ["build_matchups.py", "build_plan_data.py"]
    for m, new, want in (("chyba", True, ["refresh_models.py", *mu, *last]), ("obnova", False, ["refresh_models.py", *last])):
        calls.clear()
        mode["m"] = m
        up.update_own(new_data=new)
        assert calls == want, m
    # vlastní historie jen když si ji hráč jednou stáhl; výpadek ostatní kroky nezastaví
    (d / "data/postgame/history").mkdir()
    calls.clear()
    mode["m"] = "nic"
    up.update_own(new_data=False)
    assert calls == ["refresh_models.py", "own_history.py", "personal_model.py"]
    calls.clear()
    mode["m"] = "chyba"
    up.update_own(new_data=True)
    assert calls == ["refresh_models.py", *mu, "own_history.py", *last]


def test_versions():
    """Nová verze hry dostane hranici, i když ještě dobíhají zápasy staré; chybová odpověď API přepočet neshodí."""
    up.VERSIONS = pathlib.Path(tempfile.mkdtemp()) / "versions.json"
    now = int(up.time.time())
    news = [{"title": "Event", "date": now - 3600}]
    real = up.requests.get

    def active(answer):
        up.VERSIONS.write_text(json.dumps({"versions": {"1": {"first_seen": 0, "first_start": 0, "last_seen": now - 86400, "boundary": None}}}))
        up.requests.get = lambda *a, **k: types.SimpleNamespace(json=lambda: answer)
        return [b["title"] for b in up.track_versions(news)]
    old, new = ({"compat_version": v, "start_time": now} for v in (1, 2))
    try:
        assert active([new]) == active([new, old]) == active([old, new]) == ["Event"]
        assert active([old]) == active({"status": 429, "error": "limit"}) == []
    finally:
        up.requests.get = real


def test_raw_files():
    """Po pádu se nestahuje znovu; po posunu konce okna jen soubory, které přes něj sahají; nové okno začne načisto."""
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "data").mkdir()
    up.ROOT, up.STATE, up.RAW, up.LOCK = d, d / "data/pipeline_state.json", d / "data/raw", d / "data/lock"
    base = [{"key": f"g/{n}.vortex", "kind": "base", "rows": 5e6, "min_start_time": lo, "max_start_time": lo + 999}
            for n, lo in (("a", 1000), ("b", 2000))]
    got = []

    def ingest(files, start, end):
        for f in files:
            p = up.RAW / f"{up.out_name(f)}.parquet"
            if not p.exists():
                p.write_text("")
                got.append(f["key"][2])

    def crash(*a):
        raise SystemExit("selhalo")
    real = up.lake.table_files, up.updates, up.ingest, up.run, sys.argv
    up.lake.table_files, up.ingest, up.run, sys.argv = lambda t: base, ingest, crash, ["update_pipeline.py"]
    try:
        for starts, want in (((1000,), "ab"), ((1000,), ""), ((1000, 2500), "b"), ((1000, 2500), ""), ((1000,), "b"), ((1500,), "ab")):
            up.updates = lambda major, s=starts: [{"title": str(t), "ts": t, "url": "", "source": ""} for t in s]
            got.clear()
            up.LOCK.unlink(missing_ok=True)   # jinak ho uvolní až konec procesu
            try:
                up.main()
                raise AssertionError("měl spadnout")
            except SystemExit as e:
                assert str(e) == "selhalo" and "".join(got) == want, (starts, got, e)
    finally:
        up.lake.table_files, up.updates, up.ingest, up.run, sys.argv = real


def test_push():
    """Nedostupný GitHub přepočet nezastaví a push se zopakuje, i když už není co commitnout."""
    d = pathlib.Path(tempfile.mkdtemp())
    repo, remote = d / "repo", d / "remote.git"

    def git(*a, cwd=repo):
        return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    for f in ("reports/a.csv", "data/tags/b.csv"):
        (repo / f).parent.mkdir(parents=True)
        (repo / f).write_text("1")
    git("init", "-q", "-b", "main")
    git("config", "user.name", "test")
    git("remote", "add", "origin", remote.as_posix())
    up.ROOT, up.PUSH = repo, repo / "data/push_pending"
    up.commit("zpráva")
    assert up.PUSH.exists() and git("log", "--format=%s") == "zpráva"
    git("init", "-q", "--bare", "-b", "main", remote.as_posix(), cwd=d)
    up.commit("nic nového")
    assert not up.PUSH.exists() and git("log", "--format=%s", "main", cwd=remote) == "zpráva"


def test_train_times():
    """Tréninkové časy pokrývají zápas rovnoměrně a nehromadí se v poslední sekundě."""
    con = duckdb.connect()
    con.execute("CREATE TABLE matches AS SELECT range::INT AS match_id, (1500 + range % 1200)::INT AS duration_s FROM range(24000)")
    build_states.train_times(con, .042)
    n, seconds, past, last, windows = con.execute("""
    SELECT count(*), (SELECT sum(duration_s) FROM matches), count(*) FILTER (t < 0 OR t >= duration_s),
           count(*) FILTER (t = duration_s - 1), count(DISTINCT (match_id, t // 300))
    FROM train_q JOIN matches USING (match_id)
    """).fetchone()
    assert past == 0 and windows == n and abs(n * 300 / seconds - 1) < .01, (n, seconds, past, windows)
    assert last < 3 * 24000 / 300, last


def test_views():
    """Nedostupná tabulka, kterou projekt nepoužívá, nesmí zastavit přepočet."""
    old = lake.manifest
    lake.manifest = lambda: {"views": {n: {"sql": "SELECT 7 AS id"} for n in lake.ASSETS}
                             | {"assets.sounds": {"sql": "SELECT * FROM read_json('/neexistuje.json')"}}}
    try:
        con = duckdb.connect()
        lake.create_views(con)
        assert all(con.execute(f"SELECT id FROM {n}").fetchall() == [(7,)] for n in lake.ASSETS)
    finally:
        lake.manifest = old


def test_fallback():
    """Předmět, který hrdina skoro nekupuje: obecná hodnota očištěná o hrdiny, snížená o RARE_WPA."""
    base = pathlib.Path(tempfile.mkdtemp())
    (base / "data/models").mkdir(parents=True)
    (base / "data/tags").mkdir()
    shutil.copy(ROOT / "data/tags/heroes.csv", base / "data/tags/heroes.csv")
    items = pd.read_csv(ROOT / "data/tags/items.csv")
    joblib.dump({"model": None, "ctx": [], "item_tags": (), "hero_codes": {}, "items": items}, base / "data/models/context_hgb.joblib")
    a = advisor.load_assets(base)
    wpa = pd.read_csv(ROOT / "reports/wpa_items_hero_adjusted.csv").set_index("name").wpa
    own = pd.read_csv(ROOT / "reports/hero_wpa.csv").set_index(["hero_id", "name"]).wpa_shrunk
    assert len(a.global_wpa) > 100 and len(a.hero_wpa) > 1000
    assert all(abs(v - (wpa[a.items.at[i, "name"]] / 100 - advisor.RARE_WPA)) < 1e-9 for i, v in a.global_wpa.items())
    assert all(abs(v - own[h, a.items.at[i, "name"]] / 100) < 1e-9 for (h, i), v in a.hero_wpa.items())


for t in (test_reason, test_verdict, test_hand_over, test_pipeline, test_versions, test_raw_files, test_push, test_train_times,
          test_views, test_fallback):
    t()
    print(t.__name__, "OK")
