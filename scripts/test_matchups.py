"""Testy vlivu soupeřů, osobní zkušenosti a plánovače buildu bez hry a bez sítě: python scripts/test_matchups.py"""
import json
import pathlib
import sys

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import advisor  # noqa: E402
import advisor_service as svc  # noqa: E402
import build_planner as bp  # noqa: E402
import matchups as mu  # noqa: E402
import personal_model as pm  # noqa: E402


def check_plan(a, p, owned=(), t0=0.0, nw0=None):
    """Rozpočet, místa, sleva za součástku, žádný předmět dvakrát ani součástka po vylepšení."""
    have, spent, last = set(owned), sum(int(a.items.at[i, "cost"]) for i in owned), t0
    for s in p["steps"]:
        i = s["item_id"]
        assert i not in have and s["t"] >= last - 1e-6, s
        assert not any(i in a.parts.get(x, ()) for x in have), "součástka už vlastněného"
        used = have & a.parts.get(i, set())
        assert s["pay"] == a.items.at[i, "cost"] - sum(a.items.at[x, "cost"] for x in used), s
        before = len(have)
        have = (have - used) | {i}
        spent += s["pay"]
        last = s["t"]
        assert len(have) <= max(before, 12), len(have)
    assert spent == p["spent"] <= p["budget"], (spent, p["spent"], p["budget"])


def test_lane():
    ps = [{"account_id": k, "team": 2 + k // 6, "hero_id": 10 + k, "lane": (1, 1, 4, 4, 6, 6)[k % 6]} for k in range(12)]
    assert mu.lane_enemies(ps, 2) == [18, 19]
    for p in ps:
        p["lane"] = 0                     # přenos linku ještě nezná
    assert mu.lane_enemies(ps, 2) == []
    del ps[2]["lane"]
    assert mu.lane_enemies(ps, 2) == []


def test_terms():
    m = mu.Matchups(team={(1, 7): .004, (1, 8): -.001}, lane={(1, 7): 100.0}, per_soul=4e-5, personal={(3, 1): (5.0, 10)})
    r = mu.terms(m, 3, [7, 8], [7], [1, 2])
    assert abs(r.team[1] - .003) < 1e-9 and r.team[2] == 0 and r.vs_top[1] == 7 and abs(r.lane[1] - .004) < 1e-9
    assert abs(r.personal[1] - 5 / 1010) < 1e-9 and r.personal[2] == 0      # 10 her nesmí přebít obecná data
    e = mu.terms(m, 3, [], [], [1, 2])
    assert (e[["team", "lane"]] == 0).all().all()


def test_planner(a):
    heroes = sorted(a.plan.values.hero_id.unique())
    rng = np.random.default_rng(0)
    for h in heroes:
        foes = [int(x) for x in rng.choice([x for x in heroes if x != h], 6, replace=False)]
        p = advisor.match_plan(a, int(h), foes, foes[:2])
        check_plan(a, p)
        assert p["spent"] >= 0.85 * p["budget"], (h, p["spent"], p["budget"])
        own = [s["item_id"] for s in p["steps"][:4] if not s["upgrades"]]
        own = [i for i in own if not any(i in a.parts.get(x, ()) for x in own)]
        q = advisor.match_plan(a, int(h), foes, foes[:2], own, 700.0, 9000.0)
        check_plan(a, q, own, 700.0)
        assert not {s["item_id"] for s in q["steps"]} & set(own)
    odd = [int(i) for i in a.items.index if i not in set(a.plan.values[a.plan.values.hero_id == heroes[0]].item_id)][:2]
    advisor.match_plan(a, int(heroes[0]), [], [], odd + [999999999], 900.0, 100.0)   # neznámý předmět, málo soulů


def test_opponents_matter(a):
    """Jiní soupeři musí umět build změnit; pořadí soupeřů ne."""
    h, foes = 1, [13, 17, 7, 10, 19, 50]
    names = lambda f, lane: [s["item_id"] for s in advisor.match_plan(a, h, f, lane)["steps"]]  # noqa: E731
    assert names(foes, foes[:2]) == names(foes[::-1], foes[1::-1])
    ids = [int(x) for x in a.heroes.index if x != h]
    assert len({tuple(names(ids[k:k + 6], ids[k:k + 2])) for k in range(0, 30, 6)}) >= 3


def test_personal():
    class WP:
        def predict_proba(self, x): return np.column_stack([np.full(len(x), .4), np.full(len(x), .6)])   # noqa: E704

    def match(mid, won, mode_items):
        return [{"acc": k, "team": k // 6, "hero": 20 + k, "lane": (1, 1, 4, 4, 6, 6)[k % 6], "won": won == (k < 6), "at": mid,
                 "ts": np.array([180., 360., 900.]), "nw": np.array([1000., 2000., 6000.]), "k": np.zeros(3),
                 "items": mode_items if k == 0 else []} for k in range(12)]
    ms = {i: match(i, i % 2 == 0, [(100, 5), (300, 5), (200, 6), (50, 7), (0, 8)]) for i in range(6)}
    d = pm.build(ms, 0, WP(), {5: 2, 6: 3, 7: 9, 8: 1}, {(20, 5, 0): .1})
    assert d["games"] == 6 and d["heroes"] == {"20": [6, 3]} and set(d["items"]["20"]) == {"5", "6"}   # tier 9 a čas 0 ne
    s, n, w = d["items"]["20"]["5"]
    assert n == 6 and w == 3 and abs(s - (3 * .4 - 3 * .6 - .6)) < 1e-6
    assert d["foes"]["26"] == [6, 3, 6, 3] and d["foes"]["28"] == [6, 3, 0, 0]
    assert d["pace"]["20"][1] == [180, 1000] and d["pace"]["20"][-1][0] == 900
    assert pm.build(ms, 99, WP(), {}, {})["games"] == 0
    json.dumps(d)


def test_endpoint():
    for q in ("", "hero=x", "hero=1&team=1;2", "hero=1&team=1,2,3,4,5,6,7", "hero=1&lane=../x", "hero=1&team=--help"):
        assert svc.plan(q)[2] == 400, q
    body, _, code = svc.plan("hero=1&team=13,17&lane=13")
    d = json.loads(body)
    assert code == 200 and d["steps"] and [r["lane"] for r in d["record"]] == [True, False]
    assert svc.plan("hero=1&team=13&lane=17")[2] == 500        # soupeř na lince musí být v týmu
    assert len(svc.hero_list()) > 30


if __name__ == "__main__":
    light = advisor.load_light()
    light.mu.me, light.mu.personal = {}, {}
    test_lane()
    test_terms()
    test_personal()
    test_planner(light)
    test_opponents_matter(light)
    test_endpoint()
    print("OK")
