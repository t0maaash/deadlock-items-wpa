"""Testy pravidla návrhů a akcí na buildu: python scripts/test_builds.py"""
import pathlib
import sys
import tempfile

import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import build_store as bs  # noqa: E402
import builds  # noqa: E402

# 1–4 weapon T3, 5 vitality T3, 6 weapon T2 = součástka předmětu 3
ITEMS = pd.DataFrame({"tier": [3, 3, 3, 3, 3, 2], "slot": ["weapon"] * 4 + ["vitality", "weapon"]}, index=[1, 2, 3, 4, 5, 6])
PICK = pd.DataFrame({"hero_id": 9, "item_id": [1, 2, 3, 4, 5, 6], "rate": [.5, .5, .5, .01, .5, .5]})
HERO = pd.Series({0: 9})


def run(games, diffs, same_slot=True):
    buys = pd.DataFrame([(0, g, i) for g, l in enumerate(games) for i in l], columns=["key", "game", "item_id"])
    cand = pd.DataFrame([(0, g, i, j, d) for g, l in enumerate(games) for i in l for j, d in diffs(g, i).items()],
                        columns=["key", "game", "item_id", "alt", "diff"])
    e = builds.eligible(builds.shares(buys), ITEMS, PICK, {3: {6}}, HERO, same_slot)
    return [(r.item_id, r.alt) for r in builds.suggest(cand, e).itertuples()]


def test_rule():
    five = [[1]] * 5
    assert run(five, lambda g, i: {2: 2.0, 3: 1.5}) == [(1, 2)]                 # nejlepší náhrada, jen jedna za předmět
    assert run(five, lambda g, i: {4: 5.0, 5: 5.0}) == []                       # málo kupovaný / jiný typ
    assert run(five, lambda g, i: {5: 5.0}, same_slot=False) == [(1, 5)]
    assert run(five, lambda g, i: {2: 0.8}) == []                               # moc malý rozdíl
    assert run(five, lambda g, i: {2: 9.0 if g == 0 else -0.5}) == []           # jedna výjimečná hra
    assert run([[1], [1], [3], [3], [3]], lambda g, i: {2: 2.0}) == [(3, 2)]    # 1 jen ve 40 % her: do základu nepatří
    assert run([[1, 2]] * 5, lambda g, i: {2: 3.0} if i == 1 else {}) == []     # náhrada už v buildu je
    assert run([[1, 6]] * 5, lambda g, i: {3: 3.0} if i == 1 else {}) == []     # náhrada je vylepšení předmětu z buildu


def test_update():
    """Celý přepočet: návrh, odmítnutí, přijetí. Součástka náhrady v buildu (7) návrhu nebrání, stejně jako v kontrole 3."""
    import types
    a = types.SimpleNamespace(items=ITEMS.assign(name=list("ABCDEF")), parts={3: {6}, 2: {7}})
    a.items.loc[7] = [1, "weapon", "G"]
    tim = pd.DataFrame({"q": [[0, 0, 0, 900]]}, index=pd.MultiIndex.from_tuples([(9, 2)]))

    def buy(i, tier, into=None, **diff):
        return {"item_id": i, "tier": tier, "into": into, "name": str(i), "slot": "weapon", "t": 100 * i,
                "diff": {k[1:]: v for k, v in diff.items()}}
    g = [{"hero": "X", "buys": [buy(7, 1), buy(1, 3, _2=2.5)]} for _ in range(6)]

    def up(h, games):
        return builds.update_hero(h, 9, games, a, tim, PICK, 0)
    h = up(None, g)
    assert [(s["item"], s["alt"], s["wins"], s["t"]) for s in h["suggestions"]] == [(1, 2, 6, 900)]
    assert not up(None, g[:4])["suggestions"] and up(None, g[:2]) is None
    bs.act(h, "reject", {"item": 1, "alt": 2})
    assert not up(h, g)["suggestions"] and not up(h, g + g[:4])["suggestions"] and up(h, g + g[:5])["suggestions"]
    bs.act(h, "accept", {"item": 1, "alt": 2})
    h = up(h, g + g)   # předmět 1 se dál kupuje, build ale zůstává podle rozhodnutí
    assert bs.items(h) == [2, 7] and len(h["versions"]) == 2 and not h["suggestions"]


def test_patch():
    """S novým patchem přestane platit odmítnutí, build a historie zůstanou."""
    h = hero() | {"window": {"start": 1, "title": "A"}, "rejected": [{"item": 1, "alt": 2, "games": 6}]}
    h["info"] = {str(i): {"name": str(i), "t": i} for i in (1, 3)}
    g = [{"hero": "X", "buys": []} for _ in range(3)]
    same = builds.update_hero(h, 9, g, None, None, None, 0, {"start": 1, "title": "A"})
    assert same["rejected"]
    h["versions"].append({"v": 2, "at": 0, "items": [3], "note": ""})
    new = builds.update_hero(h, 9, g, None, None, None, 0, {"start": 2, "title": "B"})
    assert not new["rejected"] and bs.items(new) == [3] and new["window"]["title"] == "B"


def test_plan():
    """Živě: vlastněné a dávno přeskočené předměty zmizí, horší volba dostane vysvětlení, stejně dobrá ne."""
    import types

    import advisor
    cand = pd.DataFrame({"tier": 3, "slot": ["weapon", "weapon", "weapon", "weapon", "vitality"], "name": list("ABCDE"), "combo": [.00, .03, .025, -.01, .04], "combo_rel": 0.0},
                        index=[1, 2, 3, 4, 5])
    old, advisor.reasons = advisor.reasons, lambda *a: ["důvod"]
    b = {"versions": [{"items": [1, 3, 4, 9]}], "info": {"1": {"t": 900}, "3": {"t": 1000}, "4": {"t": 100}, "9": {"t": 950}}}
    p = advisor.build_plan(types.SimpleNamespace(), cand, {}, {}, b, 800)
    advisor.reasons = old
    assert [x["item_id"] for x in p] == [1, 3]      # 4 je dávno po čase, 9 už mám
    # B je stejného typu, proto má přednost před lepším E; u předmětu 3 zbývá jen E jiného typu
    assert p[0]["better"]["name"] == "B" and p[0]["better"]["same_slot"] and p[0]["better"]["gap_pb"] == 3.0 and p[0]["better"]["why"] == ["důvod"]
    assert p[1]["better"]["name"] == "E" and not p[1]["better"]["same_slot"] and p[1]["rank"] == 3
    b["versions"][0]["items"].append(5)
    advisor.reasons = lambda *a: []
    assert advisor.build_plan(types.SimpleNamespace(), cand, {}, {}, b, 800)[1]["better"] is None   # E už v buildu je
    advisor.reasons = old


def hero():
    s = {"item": 1, "alt": 2, "item_name": "A", "alt_name": "B", "alt_info": {"name": "B"}}
    return {"total": 6, "versions": [{"v": 1, "at": 0, "items": [1, 3], "note": ""}], "rejected": [], "info": {},
            "suggestions": [s]}


def test_actions():
    h = hero()
    bs.act(h, "accept", {"item": 1, "alt": 2})
    assert bs.items(h) == [2, 3] and h["versions"][-1]["v"] == 2 and not h["suggestions"] and h["info"]["2"]
    assert h["rejected"] == [{"item": 2, "alt": 1, "games": 6}]            # hned se nenavrhne zpět
    bs.act(h, "revert", {"v": 1})
    assert bs.items(h) == [1, 3] and [v["v"] for v in h["versions"]] == [1, 2, 3]
    assert h["rejected"][1:] == [{"item": 1, "alt": 2, "games": 6}]        # ani výměna, kterou jsem právě vrátil
    h = hero()
    bs.act(h, "reject", {"item": 1, "alt": 2})
    assert bs.items(h) == [1, 3] and h["rejected"] == [{"item": 1, "alt": 2, "games": 6}]
    for action, body in (("accept", {"item": 1, "alt": 99}), ("accept", {}), ("revert", {"v": 7}), ("smazat", {"item": 1, "alt": 2})):
        h = hero()
        try:
            bs.act(h, action, body)
            raise AssertionError(action)
        except bs.BuildError:
            assert bs.items(h) == [1, 3]
    d = pathlib.Path(tempfile.mkdtemp())
    with bs.Builds(d) as b:
        b.data["1"] = hero()
    try:
        with bs.Builds(d) as b:
            b.data.clear()
            raise RuntimeError
    except RuntimeError:
        pass
    assert list(bs.load(d / "builds.json")) == ["1"]   # po chybě se nic nepřepíše


for t in (test_rule, test_update, test_patch, test_plan, test_actions):
    t()
    print(t.__name__, "OK")
