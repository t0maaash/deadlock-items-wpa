"""Placebo testy WPA (fáze 5).

A) Falešné předměty z náhodných stavů – test zkreslení (bias).
   Pro každý předmět i vezmeme „falešné nákupy“ v náhodných stavech hry (out-of-fold tréninkové stavy, kde se nic
   nekupuje), se stejným rozložením jako skutečné nákupy podle hrdiny kupujícího a času (A1), resp. i podle koše
   pre-buy WP (A2). Falešný předmět nemá žádný účinek, takže jeho WPA = mean(won − p) má být ≈ 0.
   Nenulová hodnota = část WPA, kterou by předmět dostal jen proto, že se kupuje v situacích, které model systematicky
   špatně odhaduje (podle hrdiny / času / WP).
     placebo_i = Σ_s w_is · μ_s,   w_is = podíl nákupů předmětu i ve stratu s,   μ_s = mean(won − p) náhodných stavů v s
   Porovnání s chybou skutečného WPA: z_i = placebo_i / SE_i (kolik předmětů by vyšlo „významných“ jen díky chybě modelu).

B) Permutace štítků předmětů – test standardních chyb.
   Na zápasech jednoho foldu se ve stratech (tier, hrdina, 5min okno) náhodně prohodí, který předmět byl koupen.
   Falešné předměty mají stejný výběr situací jako skutečné, ale žádný vlastní efekt, takže jejich odchylka od
   očekávání má být jen šum: podíl |z| > 1,96 má být ≈ 5 %, pokud jsou naše SE správné.

    python scripts/placebo_wpa.py [--reps 5]

Vstupy: data/oof/*.parquet, data/states/heroes/*.parquet, data/purchase_wp/*.parquet, reports/wpa_items.csv
Výstupy: reports/placebo_items.csv, reports/placebo_permutation.csv
"""
from __future__ import annotations

import argparse

import duckdb
import numpy as np
import pandas as pd


def bias_test(con: duckdb.DuckDBPyConnection, strata: list[str], tag: str) -> pd.DataFrame:
    keys = ", ".join(strata)
    return con.sql(f"""
    WITH pool AS (
      SELECT {keys}, count(*) n, avg(r) mu, var_samp(r) v FROM pool_rows GROUP BY ALL
    ), buys AS (
      SELECT tier, name, {keys}, count(*) c FROM buy_rows GROUP BY ALL
    ), tot AS (
      SELECT tier, name, sum(c) total FROM buys GROUP BY ALL
    )
    SELECT b.tier, b.name,
           sum(b.c * p.mu) / sum(b.c) AS placebo_{tag},
           sqrt(sum(b.c * b.c * p.v / p.n)) / sum(b.c) AS placebo_{tag}_se,
           sum(b.c) / any_value(t.total) AS coverage_{tag}
    FROM buys b JOIN pool p USING ({keys}) JOIN tot t ON t.tier = b.tier AND t.name = b.name
    GROUP BY ALL
    """).df()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=5)
    args = ap.parse_args()
    con = duckdb.connect()
    con.execute("SET memory_limit='8GB'; SET temp_directory='data/duckdb_tmp'")

    # ---------- A) zkreslení z náhodných stavů ----------
    # náhodné stavy z pohledu týmu -> jeden řádek na hrdinu v týmu (hrdina "kupujícího")
    con.execute("""
    CREATE TEMP TABLE pool_rows AS
    SELECT h.hero_id, least(o.t // 60, 59)::INT mb, least(o.t // 300, 11)::INT tb,
           least(floor(o.p * 10), 9)::INT wpb, o.won - o.p AS r
    FROM 'data/oof/*.parquet' o JOIN 'data/states/heroes/*.parquet' h USING (match_id, team)
    """)
    con.execute("""
    CREATE TEMP TABLE buy_rows AS
    SELECT tier, name, hero_id, least(t // 60, 59)::INT mb, least(t // 300, 11)::INT tb,
           least(floor(pre_wp * 10), 9)::INT wpb
    FROM 'data/purchase_wp/*.parquet'
    """)
    n_pool = con.execute("SELECT count(*), avg(r) FROM pool_rows").fetchall()[0]
    print(f"náhodných stavů × hrdinů: {n_pool[0]:,}, průměrné reziduum {n_pool[1] * 100:+.3f} pb")

    a1 = bias_test(con, ["hero_id", "mb"], "a1")          # hrdina × minuta
    a2 = bias_test(con, ["hero_id", "tb", "wpb"], "a2")       # hrdina × 5min okno × koš WP po 10 %
    w = pd.read_csv("reports/wpa_items.csv")
    res = w[["tier", "name", "buys", "wpa", "se"]].merge(a1, on=["tier", "name"]).merge(a2, on=["tier", "name"])
    for tag in ("a1", "a2"):
        res[f"placebo_{tag}"] *= 100
        res[f"placebo_{tag}_se"] *= 100
        res[f"z_{tag}"] = res[f"placebo_{tag}"] / np.sqrt(res["se"] ** 2 + res[f"placebo_{tag}_se"] ** 2)
    res["wpa_minus_a2"] = res["wpa"] - res["placebo_a2"]
    res = res.round(4)
    res.to_csv("reports/placebo_items.csv", index=False)

    big = res[res["buys"] >= 1000]
    print(f"\nA) Placebo z náhodných stavů ({len(big)} předmětů s ≥ 1 000 nákupy), pb:")
    rows = []
    for tag, label in (("a1", "hrdina × minuta"), ("a2", "hrdina × 5 min × koš WP")):
        pv = big[f"placebo_{tag}"]
        rows.append({"placebo": label, "prumer": pv.mean(), "sd_mezi_predmety": pv.std(), "max_abs": pv.abs().max(),
                     "vyznamnych": int((big[f"z_{tag}"].abs() > 1.96).sum()),
                     "sd_skutecneho_wpa": big["wpa"].std(),
                     "korelace_s_wpa": pv.corr(big["wpa"]), "pokryti_min": big[f"coverage_{tag}"].min()})
    summ = pd.DataFrame(rows).round(3)
    print(summ.to_string(index=False))
    print("\nPředměty s největším placebo efektem (A2):")
    print(big.reindex(big["placebo_a2"].abs().sort_values(ascending=False).index)
          [["tier", "name", "buys", "wpa", "se", "placebo_a1", "placebo_a2", "z_a2"]].head(10).to_string(index=False))

    # ---------- B) permutace štítků (jen fold 0) ----------
    df = con.sql("""
    SELECT match_id, tier, name, hero_id, (t // 300)::INT tb, won - pre_wp AS r
    FROM 'data/purchase_wp/*.parquet' WHERE fold = 0
    """).df()
    df["stratum"] = df.groupby(["tier", "hero_id", "tb"]).ngroup()
    df["e"] = df["r"] - df.groupby("stratum")["r"].transform("mean")   # odchylka od očekávání ve stratu
    rng = np.random.default_rng(0)
    perm_rows = []
    order = np.argsort(df["stratum"].to_numpy(), kind="stable")
    strat_sorted = df["stratum"].to_numpy()[order]
    bounds = np.flatnonzero(np.diff(strat_sorted)) + 1
    names = df["name"].to_numpy()
    for rep in range(args.reps):
        fake = names.copy()
        for idx in np.split(order, bounds):
            fake[idx] = names[rng.permutation(idx)]
        d = pd.DataFrame({"match_id": df["match_id"], "tier": df["tier"], "name": fake, "e": df["e"]})
        g = d.groupby(["tier", "name", "match_id"])["e"].agg(["sum", "size"]).reset_index()
        g["sq"] = g["sum"] ** 2
        it = g.groupby(["tier", "name"]).agg(buys=("size", "sum"), s=("sum", "sum"), sq=("sq", "sum")).reset_index()
        it["dev"] = it["s"] / it["buys"] * 100
        it["se"] = np.sqrt(it["sq"]) / it["buys"] * 100
        it["z"] = it["dev"] / it["se"]
        it["rep"] = rep
        perm_rows.append(it[it["buys"] >= 200])
    perm = pd.concat(perm_rows)
    perm[["tier", "name", "rep", "buys", "dev", "se", "z"]].round(4).to_csv("reports/placebo_permutation.csv",
                                                                            index=False)
    print(f"\nB) Permutace ({args.reps}×, fold 0, {perm.groupby('rep').size().iloc[0]} falešných předmětů na opakování):")
    print(f"   podíl |z| > 1,96: {(perm['z'].abs() > 1.96).mean() * 100:.1f} % (očekáváno 5 %), "
          f"|z| > 2,58: {(perm['z'].abs() > 2.58).mean() * 100:.1f} % (očekáváno 1 %), sd(z) = {perm['z'].std():.3f}")
    # pro srovnání: skutečné předměty ve stejném foldu vůči stejnému očekávání
    real = df.groupby(["tier", "name", "match_id"])["e"].agg(["sum", "size"]).reset_index()
    real["sq"] = real["sum"] ** 2
    ri = real.groupby(["tier", "name"]).agg(buys=("size", "sum"), s=("sum", "sum"), sq=("sq", "sum"))
    ri = ri[ri["buys"] >= 200]
    rz = (ri["s"] / np.sqrt(ri["sq"]))
    print(f"   skutečné předměty (stejná strata): podíl |z| > 1,96: {(rz.abs() > 1.96).mean() * 100:.1f} %, "
          f"sd(z) = {rz.std():.2f}")


if __name__ == "__main__":
    main()
