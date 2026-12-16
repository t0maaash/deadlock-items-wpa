"""Fáze 2 živého poradce: tagy hrdinů (PLAN_LIVE.md, oddíl 2).

Místo ručního odhadu (u novějších hrdinů by šlo o hádání) se tagy odvozují:
- typ poškození z dat: podíl útraty hrdiny za spirit vs. weapon předměty (data/states/purchase),
- CC a léčení ze schopností hrdiny v assets API. CC: schopnost má nenulovou vlastnost (včetně vylepšení
  T1–T3) nebo popis odpovídající vzoru. Léčení: jen nenulová vlastnost v základu schopnosti (popisy
  zmiňují léčení i u schopností, které neléčí; léčení jen z vylepšení je u skoro všech hrdinů).
  Obecné schopnosti (melee, parry, zipline) se ignorují.
Ruční opravy jsou v OVERRIDES a v tabulce se označí ve sloupci `manual`.

    python scripts/build_hero_tags.py

Výstup: data/tags/heroes.csv (v gitu)
"""
from __future__ import annotations

import pathlib
import re

import duckdb
import pandas as pd
import requests

API = "https://api.deadlock-api.com/v1/assets"
OUT = pathlib.Path("data/tags/heroes.csv")

HARD_CC = re.compile(r"stun|immobili|sleep|petrif|silenc|tether|lift|pull|freez|hook|knock|grab|root|suspend|"
                     r"disarm|fear|throw|toss|cocoon|trap", re.I)
SOFT_CC = re.compile(r"slow", re.I)
HEAL = re.compile(r"heal(?!th)|regen|lifesteal|healthsteal|lifedrain|life_drain|restor", re.I)
NOT_CC = re.compile(r"resist|immun|reduction|zipline", re.I)   # odolnost proti CC, ne CC
GENERIC = re.compile(r"zip_?line|parry|^ability_|melee", re.I)
NOT_HEAL = re.compile(r"penalty|reduc|nonhero|non_hero|stamina|ammo", re.I)
# hrdina -> přepsané hodnoty (jen kde automatika prokazatelně selže)
OVERRIDES: dict[str, dict[str, int]] = {}


def num(v) -> float:
    try:
        return float(str(v).rstrip("ms%"))
    except ValueError:
        return 0.0


def ability_flags(ab: dict) -> dict[str, bool]:
    props = {k: num((v or {}).get("value", 0)) for k, v in (ab.get("properties") or {}).items()}
    for up in ab.get("upgrades") or []:
        for pu in up.get("property_upgrades") or []:
            props[pu["name"]] = props.get(pu["name"], 0) + abs(num(pu.get("bonus", 0)))
    base = [k for k, v in (ab.get("properties") or {}).items() if num((v or {}).get("value", 0)) != 0]
    names = [k for k, v in props.items() if v != 0]
    desc = ab.get("description") or ""
    if isinstance(desc, dict):
        desc = " ".join(str(v) for v in desc.values() if v)
    desc = re.sub(r"<[^>]+>", " ", desc)
    words = names + [desc]
    return {
        "hard_cc": any(HARD_CC.search(w) and not NOT_CC.search(w) for w in words),
        "soft_cc": any(SOFT_CC.search(w) and not NOT_CC.search(w) for w in words),
        "heal": any(HEAL.search(w) and not NOT_HEAL.search(w) for w in base),
    }


def main() -> None:
    heroes = requests.get(f"{API}/heroes", timeout=60).json()
    items = requests.get(f"{API}/items", timeout=60).json()
    spend = duckdb.sql("""
      SELECT hero_id,
             sum(cost) FILTER (WHERE slot='spirit') / sum(cost) FILTER (WHERE slot IN ('spirit','weapon')) spirit_share,
             count(DISTINCT match_id) n_matches
      FROM 'data/states/purchase/*.parquet' GROUP BY 1
    """).df().set_index("hero_id")
    rows = []
    for h in heroes:
        if h["id"] not in spend.index:
            continue
        abil = [a for a in items if a.get("type") == "ability" and a.get("hero") == h["id"]
                and a.get("ability_type") in ("signature", "ultimate", "innate")
                and not GENERIC.search(a.get("name", "") + " " + a.get("class_name", ""))]
        flags = {a["name"]: ability_flags(a) for a in abil}
        row = {"hero_id": h["id"], "name": h["name"], "hero_type": h.get("hero_type"),
               "spirit_share": round(float(spend.loc[h["id"], "spirit_share"]), 3),
               "n_matches": int(spend.loc[h["id"], "n_matches"])}
        ss = row["spirit_share"]
        row["dmg_type"] = "spirit" if ss >= 0.6 else "weapon" if ss <= 0.4 else "hybrid"
        for k in ("hard_cc", "soft_cc", "heal"):
            src = [n for n, f in flags.items() if f[k]]
            row[k] = len(src)
            row[f"{k}_abilities"] = "; ".join(src)
        row["manual"] = 0
        if h["name"] in OVERRIDES:
            row.update(OVERRIDES[h["name"]])
            row["manual"] = 1
        rows.append(row)
    df = pd.DataFrame(rows).sort_values("hero_id")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT, index=False)
    print(f"{len(df)} hrdinů -> {OUT}")
    print(df[["hero_id", "name", "spirit_share", "dmg_type", "hard_cc", "soft_cc", "heal",
              "hard_cc_abilities", "heal_abilities"]].to_string(index=False, max_colwidth=60))


if __name__ == "__main__":
    main()
