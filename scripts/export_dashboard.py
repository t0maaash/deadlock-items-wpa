"""Export výsledků pro prezentační stránku (fáze 6) do data/dashboard/*.json ve tvaru {rows, meta}.

    python scripts/export_dashboard.py

Vstupy: reports/wpa_items.csv, reports/hero_wpa.csv, reports/reliability.csv, reports/calibration.csv,
        reports/compare_deadlock_api*.csv, reports/placebo_items.csv, data/states/heroes/*.parquet
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import time

import duckdb
import pandas as pd

OUT = pathlib.Path("data/dashboard")
STATE = pathlib.Path("data/pipeline_state.json")
# okno dat: z update_pipeline.py, jinak ruční běh od updatu 26. 11. 2026
WINDOW = (json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else
          {"window_title": "Minor Update - 11-26-2026", "window_start": 1795713708, "every": 3,
           "computed_at": None})
CODE = pathlib.Path(__file__).read_text(encoding="utf-8")


def dump(name: str, df: pd.DataFrame, inputs: str, note: str) -> None:
    rows = json.loads(df.to_json(orient="records", force_ascii=False))
    meta = [{"label": "export_dashboard.py", "value": CODE, "type": "code", "lang": "python"},
            {"label": "Vstup", "value": inputs}, {"label": "Pozn.", "value": note},
            {"label": "Data", "value": "deadlock-api data lake, match_player (base soubory, každý "
                                       f"~{WINDOW['every']}.), zápasy od updatu {WINDOW['window_title']} "
                                       f"({dt.datetime.fromtimestamp(WINDOW['window_start'], dt.timezone.utc):%Y-%m-%d %H:%M} UTC)"
                                       + (f" do updatu {WINDOW.get('window_end_title')} "
                                          f"({dt.datetime.fromtimestamp(WINDOW['window_end'], dt.timezone.utc):%Y-%m-%d %H:%M} UTC)"
                                          if WINDOW.get("window_end") else " do současnosti") + ", "
                                       "Normal mód, Ranked + Unranked"}]
    (OUT / f"{name}.json").write_text(json.dumps({"rows": rows, "meta": meta}, ensure_ascii=False), encoding="utf-8")
    print(name, len(rows))


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    n_matches = con.sql("SELECT count(DISTINCT match_id) FROM 'data/states/heroes/*.parquet'").fetchall()[0][0]
    hero_matches = con.sql("SELECT hero_id, count(*) hm FROM 'data/states/heroes/*.parquet' GROUP BY 1").df()

    # předměty (model v2, WPA = WR − pre-buy WP)
    w = pd.read_csv("reports/wpa_items.csv")
    w = w[w["buys"] >= 1000].copy()
    w["pick_rate"] = (w["buys"] / (n_matches * 12) * 100).round(1)   # podíl hráčů, kteří předmět koupili
    w["buys"] = w["buys"].astype(int)
    items = w[["tier", "name", "slot", "buys", "pick_rate", "win_rate", "pre_buy_wp", "wpa", "wpa_low", "wpa_high",
               "significant", "avg_min"]]
    dump("items", items, "reports/wpa_items.csv (crossfit_wpa.py, model v2 se složením týmů)",
         "WPA = win rate − průměrná pre-buy WP (pb); interval 95 %, SE cluster-robustní po zápasech; předměty s ≥ 1 000 nákupy")

    # hrdina × předmět
    h = pd.read_csv("reports/hero_wpa.csv").merge(hero_matches, on="hero_id")
    h = h[h["buys"] >= 300].copy()
    h["pick_rate"] = (h["buys"] / h["hm"] * 100).round(1)
    h["buys"] = h["buys"].astype(int)
    hero = h[["hero", "tier", "name", "buys", "pick_rate", "win_rate", "pre_buy_wp", "wpa", "wpa_low", "wpa_high",
              "wpa_shrunk", "wpa_rel"]].round(2)
    dump("hero_items", hero, "reports/hero_wpa.csv (hero_wpa.py)",
         "wpa = WR − pre-buy WP − offset hrdiny; wpa_shrunk = empirický Bayes k celkovému WPA předmětu; "
         "wpa_rel = wpa_shrunk − průměr hrdiny v tieru; pick_rate = nákupy / zápasy hrdiny; dvojice s ≥ 300 nákupy")

    # kalibrace
    rel = pd.read_csv("reports/reliability.csv")
    rel["mean_p"] = (rel["mean_p"] * 100).round(2)
    rel["win_rate"] = (rel["win_rate"] * 100).round(2)
    dump("reliability", rel[["bin", "n", "mean_p", "win_rate"]], "reports/reliability.csv (crossfit_wpa.py)",
         "out-of-fold predikce 4,2 mil. tréninkových stavů ve 20 koších")

    # souhrnné metriky a validace
    cal = pd.read_csv("reports/calibration.csv")
    cmp_raw = pd.read_csv("reports/compare_deadlock_api.csv").set_index("tier")
    cmp_adj = pd.read_csv("reports/compare_deadlock_api_hero_adjusted.csv").set_index("tier")
    pl = pd.read_csv("reports/placebo_items.csv")
    pl = pl[pl["buys"] >= 1000]
    perm = pd.read_csv("reports/placebo_permutation.csv")
    sk = pd.read_csv("reports/skill_wpa_items.csv")
    sk = sk[sk["buys"] >= 1000]
    full = pd.read_csv("reports/wpa_items.csv")
    oof_n = int(cal.loc[cal["od_min"].astype(str).str.isdigit(), "n"].sum())
    acc = float((cal.loc[cal["od_min"].astype(str).str.isdigit(), "accuracy"]
                 * cal.loc[cal["od_min"].astype(str).str.isdigit(), "n"]).sum() / oof_n)
    summary = pd.DataFrame([
        {"key": "matches", "label": "Zápasů", "value": n_matches},
        {"key": "purchases", "label": "Nákupů", "value": int(full["buys"].sum())},
        {"key": "items", "label": "Předmětů (≥ 1 000 nákupů)", "value": len(w)},
        {"key": "significant", "label": "Významně ≠ 0", "value": int(w["significant"].sum())},
        {"key": "accuracy", "label": "Přesnost modelu WP (%)", "value": round(acc * 100, 1)},
        {"key": "spearman", "label": "Shoda s deadlock-api (Spearman)", "value": float(cmp_raw.loc["vše", "spearman"])},
        {"key": "window", "label": WINDOW["window_title"], "value": WINDOW["window_start"]},
        {"key": "window_end", "label": WINDOW.get("window_end_title") or "", "value": WINDOW.get("window_end") or 0},
        {"key": "computed", "label": "Přepočítáno", "value": WINDOW.get("computed_at") or int(pathlib.Path("reports/wpa_items.csv").stat().st_mtime)},
    ])
    dump("summary", summary, "reports/*.csv", "souhrnná čísla projektu; přesnost = out-of-fold, vážená přes časová pásma")

    validation = pd.DataFrame([
        {"id": "hero", "test": "Hrdina, kterého model nevidí", "metric": "Shoda s deadlock-api po korekci (Spearman)",
         "value": float(cmp_adj.loc["vše", "spearman"]), "unit": ""},
        {"id": "placebo", "test": "Situace: hrdina × čas × WP (placebo)", "metric": "Max. zkreslení předmětu",
         "value": round(float(pl["placebo_a2"].abs().max()), 2), "unit": "pb"},
        {"id": "placebo_sd", "test": "Situace: hrdina × čas × WP (placebo)",
         "metric": "Rozptyl placeba / rozptyl WPA", "value": round(float((pl["placebo_a2"].std() / pl["wpa"].std()) ** 2 * 100), 1),
         "unit": "%"},
        {"id": "perm", "test": "Standardní chyby (permutace)", "metric": "Falešných předmětů |z| > 1,96 (čekáno 5 %)",
         "value": round(float((perm["z"].abs() > 1.96).mean() * 100), 1), "unit": "%"},
        {"id": "skill", "test": "Skill hráče mimo model", "metric": "Max. posun WPA (vynucená korekce)",
         "value": round(float((sk["wpa_skill_k10"] - sk["wpa"]).abs().max()), 2), "unit": "pb"},
    ])
    dump("validation", validation, "reports/compare_deadlock_api_hero_adjusted.csv, placebo_items.csv, "
                                   "placebo_permutation.csv, skill_wpa_items.csv", "souhrn testů z fáze 5")


if __name__ == "__main__":
    main()
