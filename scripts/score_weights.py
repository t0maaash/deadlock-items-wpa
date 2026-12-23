"""Společné váhy složek skóre: WPA hrdiny, kontextový model, vliv nepřátel, volba top hráčů.

Zápasy z data/postgame/check (scripts/postgame_check.py) neviděl kontextový model ani WPA z --wpa-rev; vlivy nepřátel se
berou také bez nich (postgame_check.oos_team). Každá složka = koupený předmět − průměr předmětů tieru, které šlo koupit. Regrese společná, aby se stejný
signál nepočítal dvakrát. Výstup: reports/score_weights.csv; váhy se do src/advisor.py přepisují ručně.

    python scripts/score_weights.py [--per-match 0.35]
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import build_matchups as bm  # noqa: E402
import context_model as cm  # noqa: E402
import postgame_check as pc  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-match", type=float, default=0.35)
    ap.add_argument("--wpa-rev", default="db6fef5")
    args = ap.parse_args()
    a = pc.old_assets(args.wpa_rev)
    ctx = pc.sample_context(12000)
    con = pc.duckdb.connect()
    con.execute("SET threads=4; SET memory_limit='1500MB'; SET temp_directory='data/duckdb_tmp'")
    pick = f"hash(x.match_id::VARCHAR || x.item_id || '-' || x.t || '-' || x.hero_id) % 1000 < {round(1000 * args.per_match)}"
    te = cm.load(con, 0, where=pick, src=ctx)
    extra = con.execute(f"SELECT match_id, hero_id, item_id, t, any_value(enemy_heroes) enemy_heroes FROM '{ctx}' x "
                        f"WHERE {pick} GROUP BY 1, 2, 3, 4").df()
    te = te.merge(extra, on=["match_id", "hero_id", "item_id", "t"])
    te = te[te.item_id.isin(a.items.index) & te.hero_id.isin(a.hero_codes) & (te.tier <= 4)]
    out = pc.score(con, te, a, parts=True)
    out["d"] = out.r - out.groupby(cm.strata(out)).r.transform("mean")
    con.register("o", out.reset_index()[["match_id", "t", "d", "c_hero", "c_ctx", "c_pro", "c_team"]])
    con.execute("CREATE TABLE o2 AS SELECT * FROM o")
    rows = []
    for name, wh in (("celá hra", "true"), ("do 20. min", "t < 1200"), ("po 20. min", "t >= 1200")):
        for xs in (["c_hero", "c_ctx", "c_pro"], ["c_hero", "c_ctx", "c_pro", "c_team"]):
            rows += [{"cast": name, "model": "+".join(x[2:] for x in xs), "slozka": x[2:], "vaha": e, "se": s, "z": e / s}
                     for x, e, s in bm.regress(con, f"(SELECT * FROM o2 WHERE {wh})", "d", xs)]
    res = pd.DataFrame(rows)
    res.to_csv(ROOT / "reports/score_weights.csv", index=False)
    print(res.to_string(index=False, float_format=lambda v: f"{v:.2f}"))
    print((100 * out[["c_hero", "c_ctx", "c_pro", "c_team"]]).std().round(3).to_dict())


if __name__ == "__main__":
    main()
