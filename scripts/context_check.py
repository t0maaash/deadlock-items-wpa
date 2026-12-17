"""Kontrola kontextových dat (fáze 1, tagy z fáze 2): napojení na rezidua WPA a první kontrola směrů (PLAN_LIVE.md, bod 3.4).

Reziduum nákupu r = won − pre_wp (cross-fit model WP, data/purchase_wp). Pro skupinu obranných předmětů
se porovná průměrné r v kvintilech podílu útraty nepřátel za daný typ předmětů. Aby se odečetla obecná
souvislost kontextu s r (např. složení týmů, které model WP nezná), počítá se rozdíl
(skupina − ostatní předměty stejných tierů) v horním minus dolním kvintilu (difference-in-differences).
SE je clusterovaná po zápasech (bootstrap přes zápasy).

    python scripts/context_check.py

Výstup: reports/context_check.csv (+ výpis)
"""
from __future__ import annotations

import pathlib
import sys

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import lake  # noqa: E402

# skupina -> (předměty: seznam názvů nebo "tag:<tag z data/tags/items.csv>", kontext)
GROUPS = {
    "spirit_obrana": (["Spirit Shielding", "Spirit Resilience", "Witchmail"], "en_spirit_share"),
    "bullet_obrana": (["Weapon Shielding", "Bullet Resilience", "Metal Skin", "Plated Armor"], "en_weapon_share"),
    "tag_spirit_resist": ("tag:spirit_resist", "en_spirit_share"),
    "tag_bullet_resist": ("tag:bullet_resist", "en_weapon_share"),
    "tag_anti_heal": ("tag:anti_heal", "en_heal"),
    "tag_anti_cc": ("tag:anti_cc", "en_hard_cc"),
    # fáze 3: kontext z předmětů nepřátel (podíl útraty nepřátel za předměty s daným tagem)
    "tag_anti_heal_vs_predmety": ("tag:anti_heal", "en_tg_sustain_share"),
    "tag_anti_cc_vs_predmety": ("tag:anti_cc", "en_tg_cc_share"),
    "tag_shred_vs_odolnost": ("tag:shred", "en_tg_resist_share"),
}
N_BOOT = 200


def main() -> None:
    con = lake.connect()
    lake.create_views(con)
    con.execute("SET threads=6; SET memory_limit='8GB'")
    con.execute("CREATE TABLE it AS SELECT id, name FROM assets.items WHERE type='upgrade'")
    tags = pd.read_csv("data/tags/items.csv")
    heroes = pd.read_csv("data/tags/heroes.csv")

    def hero_arr(col: str) -> str:   # seznam indexovaný hero_id + 1 (pro list_transform)
        v = dict(zip(heroes.hero_id, heroes[col]))
        return "[" + ", ".join(str(v.get(i, 0)) for i in range(int(heroes.hero_id.max()) + 1)) + "]"

    con.execute(f"""
    CREATE TABLE j AS
    SELECT x.*, w.won - w.pre_wp r, w.tier, it.name,
           list_sum(list_transform(x.enemy_heroes, lambda h: {hero_arr('heal')}[h + 1])) en_heal,
           list_sum(list_transform(x.enemy_heroes, lambda h: {hero_arr('hard_cc')}[h + 1])) en_hard_cc,
           x.en_tg_sustain / nullif(x.en_sp_weapon + x.en_sp_spirit + x.en_sp_vitality, 0) en_tg_sustain_share,
           x.en_tg_cc / nullif(x.en_sp_weapon + x.en_sp_spirit + x.en_sp_vitality, 0) en_tg_cc_share,
           (x.en_tg_bullet_resist + x.en_tg_spirit_resist)
             / nullif(x.en_sp_weapon + x.en_sp_spirit + x.en_sp_vitality, 0) en_tg_resist_share
    FROM 'data/context/*.parquet' x
    JOIN 'data/purchase_wp/*.parquet' w USING (match_id, hero_id, item_id, t)
    JOIN it ON it.id = x.item_id
    """)
    n_ctx = con.execute("SELECT count(*) FROM 'data/context/*.parquet'").fetchall()[0][0]
    n_wp = con.execute("SELECT count(*) FROM 'data/purchase_wp/*.parquet'").fetchall()[0][0]
    n_j = con.execute("SELECT count(*) FROM j").fetchall()[0][0]
    print(f"kontext {n_ctx:,} nákupů, purchase_wp {n_wp:,}, napojeno {n_j:,} ({n_j / n_wp:.1%} z purchase_wp)")

    rows = []
    rng = np.random.default_rng(0)
    for g, (names, ctx) in GROUPS.items():
        if isinstance(names, str):
            names = tags.loc[tags[names.removeprefix("tag:")] == 1, "name"].tolist()
        in_list = "(" + ", ".join("'" + n.replace("'", "''") + "'" for n in names) + ")"
        tiers = con.execute(f"SELECT DISTINCT tier FROM j WHERE name IN {in_list}").fetchall()
        tiers = tuple(t[0] for t in tiers) + (-1,)
        df = con.execute(f"""
        SELECT match_id, (name IN {in_list})::INT grp, ntile(5) OVER (ORDER BY {ctx}) q, r
        FROM j WHERE tier IN {tiers} AND {ctx} IS NOT NULL AND t >= 300
        """).df()
        # součty po zápasech a buňkách (grp × kvintil) → bootstrap přes zápasy
        cell = df.groupby(["match_id", "grp", "q"]).r.agg(["sum", "count"]).unstack(["grp", "q"], fill_value=0)
        s, n = cell["sum"].to_numpy(), cell["count"].to_numpy()
        cols = list(cell["sum"].columns)

        def stat(w: np.ndarray) -> tuple[float, np.ndarray]:
            m = (w @ s) / np.maximum(w @ n, 1)
            mean = dict(zip(cols, m))
            did = (mean[(1, 5)] - mean[(0, 5)]) - (mean[(1, 1)] - mean[(0, 1)])
            return did, m

        did, m = stat(np.ones(len(cell)))
        boot = [stat(rng.poisson(1.0, len(cell)).astype(float))[0] for _ in range(N_BOOT)]
        se = float(np.std(boot, ddof=1))
        mean = dict(zip(cols, m))
        for q in range(1, 6):
            rows.append({"skupina": g, "kontext": ctx, "kvintil": q,
                         "wpa_skupina_pb": 100 * mean[(1, q)], "wpa_ostatni_pb": 100 * mean[(0, q)],
                         "n_skupina": int(n[:, cols.index((1, q))].sum())})
        rows.append({"skupina": g, "kontext": ctx, "kvintil": "DiD (5−1)", "wpa_skupina_pb": 100 * did,
                     "wpa_ostatni_pb": np.nan, "n_skupina": int(df.grp.sum()), "se_pb": 100 * se})
        print(f"{g}: DiD horní − dolní kvintil {ctx} = {100 * did:+.2f} pb (SE {100 * se:.2f}, z = {did / se:+.1f})")
    out = pd.DataFrame(rows)
    pathlib.Path("reports").mkdir(exist_ok=True)
    out.to_csv("reports/context_check.csv", index=False)
    print(out.to_string(index=False, float_format=lambda v: f"{v:.2f}"))


if __name__ == "__main__":
    main()
