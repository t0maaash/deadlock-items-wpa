"""Testy rozhodování o obnově modelů a jejich předání: python scripts/test_refresh.py"""
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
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


for t in (test_reason, test_verdict, test_hand_over, test_pipeline):
    t()
    print(t.__name__, "OK")
