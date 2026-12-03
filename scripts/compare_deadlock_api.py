"""Porovnání našeho WPA (reports/wpa_items.csv) s /v1/analytics/item-wpa-stats (deadlock-api).

Jejich WPA je relativní k ostatním předmětům stejného tieru ve stejné situaci (hrdina, 10min okno, koš WP),
naše je vůči baseline 0 (WR − pre-buy WP). Proto naše WPA centrujeme na průměr tieru (vážený nákupy)
a porovnáváme pořadí (Spearman) i hodnoty (Pearson, průměrný rozdíl).

    python scripts/compare_deadlock_api.py                                   # reports/wpa_items.csv
    python scripts/compare_deadlock_api.py --ours reports/wpa_items_hero_adjusted.csv --suffix _hero_adjusted
"""
from __future__ import annotations

import argparse
import json

import duckdb
import pandas as pd

ap = argparse.ArgumentParser()
ap.add_argument("--api", default="reports/deadlock_api_item_wpa.json")
ap.add_argument("--ours", default="reports/wpa_items.csv")
ap.add_argument("--suffix", default="")
args = ap.parse_args()
api = pd.DataFrame(json.load(open(args.api)))
con = duckdb.connect()
con.execute("INSTALL httpfs; LOAD httpfs;")
items = con.sql("SELECT id AS item_id, name FROM read_json_auto('https://api.deadlock-api.com/v1/assets/items') "
                "WHERE type = 'upgrade'").df()
api = api.merge(items, on="item_id")[["name", "wpa", "standard_error", "purchases", "grade"]]
api = api.rename(columns={"wpa": "wpa_api", "standard_error": "se_api", "purchases": "buys_api"})

ours = pd.read_csv(args.ours)
tier_mean = ours.groupby("tier").apply(lambda d: (d["wpa"] * d["buys"]).sum() / d["buys"].sum(), include_groups=False)
ours["wpa_centered"] = ours["wpa"] - ours["tier"].map(tier_mean)

m = ours.merge(api, on="name")
m = m[m["buys"] >= 1000]
print(f"Spárováno {len(m)} předmětů (n ≥ 1000 u nás).")
rows = []
for tier, d in m.groupby("tier"):
    rows.append({"tier": tier, "predmetu": len(d),
                 "spearman": d["wpa_centered"].corr(d["wpa_api"], method="spearman"),
                 "pearson": d["wpa_centered"].corr(d["wpa_api"]),
                 "prum_abs_rozdil_pb": (d["wpa_centered"] - d["wpa_api"]).abs().mean(),
                 "shoda_znamenka": ((d["wpa_centered"] > 0) == (d["wpa_api"] > 0)).mean()})
rows.append({"tier": "vše", "predmetu": len(m),
             "spearman": m["wpa_centered"].corr(m["wpa_api"], method="spearman"),
             "pearson": m["wpa_centered"].corr(m["wpa_api"]),
             "prum_abs_rozdil_pb": (m["wpa_centered"] - m["wpa_api"]).abs().mean(),
             "shoda_znamenka": ((m["wpa_centered"] > 0) == (m["wpa_api"] > 0)).mean()})
summary = pd.DataFrame(rows).round(3)
print(summary.to_string(index=False))
summary.to_csv(f"reports/compare_deadlock_api{args.suffix}.csv", index=False)

m["diff"] = m["wpa_centered"] - m["wpa_api"]
pd.set_option("display.width", 200)
print("\nNejvětší rozdíly:")
print(m.reindex(m["diff"].abs().sort_values(ascending=False).index)
       [[c for c in ("tier", "name", "buys", "wpa", "wpa_centered", "wpa_api", "diff", "avg_min") if c in m]].head(12).round(2).to_string(index=False))
m.round(3).to_csv(f"reports/compare_deadlock_api{args.suffix}_items.csv", index=False)
