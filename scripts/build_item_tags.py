"""Fáze 2 živého poradce: automatické tagy předmětů z vlastností v assets API (PLAN_LIVE.md, oddíl 2).

Tag dostane předmět, který má některou z vlastností s kladnou hodnotou. Záporná odolnost (BulletResist,
TechResist < 0) znamená snížení odolnosti nepřítele a dává tag `shred`; u vlastností v ANY_SIGN stačí
nenulová hodnota. Ruční výjimky jsou v OVERRIDES (přidat / odebrat tag podle názvu předmětu).

Předmět tieru 1–4 se zařadí, jen když ho hráči v normální hře opravdu kupují (data/states/purchase). API totiž vrací
i předměty z jiných režimů a svátečních eventů (12/2026: 69 vánočních, za 270 tisíc normálních zápasů 0 nákupů).

    python scripts/build_item_tags.py

Výstup: data/tags/items.csv (v gitu) – jeden řádek na shop předmět, sloupce = tagy 0/1.
"""
from __future__ import annotations

import pathlib

import duckdb
import pandas as pd
import requests

API = "https://api.deadlock-api.com/v1/assets/items"
OUT = pathlib.Path("data/tags/items.csv")
MIN_BUYS = 500   # nákupů v okně

# tag -> vlastnosti (stačí jedna nenulová)
RULES: dict[str, tuple[str, ...]] = {
    # obrana
    "bullet_resist": ("BulletResist", "BuffBulletResist", "BulletResistPerStack", "BulletResistBelowThreshold",
                      "DeflectionPercent", "BulletProcDeflectionPercent"),
    "spirit_resist": ("TechResist", "BuffTechResist", "TechResistBelowThreshold", "TechArmorDamageReduction",
                      "SpiritDamageReductionProc", "TechDamageReduction"),
    "health": ("BonusHealth", "BonusBaseHealth"),
    "barrier": ("CombatBarrier", "VexBarrierCombatBarrier", "GuardianWardCombatBarrier", "TechArmorGain"),
    "anti_cc": ("StatusResistancePercent", "SlowResistancePercent", "InnateStatusResistancePercent",
                "FervorStatusResistancePercent", "StatusImmuneDuration"),   # ImmunityDuration = imunita na opakování efektu, ne anti-CC
    "anti_death": ("DeathImmunityDuration",),
    # proti nepřátelům
    "anti_heal": ("HealAmpReceivePenaltyPercent", "HealAmpRegenPenaltyPercent"),
    "shred": ("BulletArmorReduction", "BulletResistReduction", "MagicResistReduction", "ResistStealAmount"),
    "cc": ("StunDuration", "SilenceDuration", "SlowPercent", "MovementSpeedSlow", "FreezeDuration", "DazeDuration",
           "TetherDuration", "FireRateSlow", "MaxSlowPercent"),
    "damage_penalty": ("OutgoingDamagePenaltyPercent", "TechPowerReduction"),
    # vlastní síla a přežití
    "sustain": ("BulletLifestealPercent", "AbilityLifestealPercentHero", "AbilityLifestealPercentHeroPassive",
                "BonusSpiritLifesteal", "HealthStealPctHero", "BonusHealthRegen", "HealOnActivate", "HealAmount",
                "LifestrikeHeal", "ActiveBonusLifesteal", "HealPercentPerHeadshot", "HealPerStack"),
    "mobility": ("BonusMoveSpeed", "BonusSprintSpeed", "ActiveBonusMoveSpeed", "Stamina", "StaminaCooldownReduction",
                 "GroundDashReductionPercent"),
    "invis": ("InvisFadeToDuration", "InvisDuration", "FullInvisDistance"),
    "weapon_dmg": ("BaseAttackDamagePercent", "BonusFireRate", "BonusClipSizePercent", "HeadShotBonusDamage",
                   "CloseRangeBonusWeaponPower", "LongRangeBonusWeaponPower", "WeaponPowerPerStack"),
    "spirit_dmg": ("TechPower", "SpiritPower", "BonusSpirit", "ImbuedTechPower", "SpiritPowerInnate"),
    "cooldown": ("CooldownReduction", "ItemCooldownReduction", "ImbuedCooldownReduction", "UltimateCooldownReduction"),
}
# ruční opravy podle popisu předmětu: název -> (přidat, odebrat)
OVERRIDES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Dispel Magic": (("anti_cc",), ()),
    "Unstoppable": (("anti_cc",), ()),
    "Mystic Vulnerability": (("shred",), ("spirit_resist",)),   # snižuje spirit resist nepřítele
    "Escalating Exposure": (("shred",), ("spirit_resist",)),    # spirit amp na cíli
    "Crushing Fists": ((), ("bullet_resist",)),                 # bullet resist debuff na nepříteli
    "Cheat Death": ((), ("anti_heal",)),                        # postih léčení jen na sobě během efektu
    "Glass Cannon": ((), ("cc",)),                              # zpomalení není CC na nepřítele
}


ANY_SIGN = {"HealAmpReceivePenaltyPercent", "HealAmpRegenPenaltyPercent", "BulletArmorReduction",
            "BulletResistReduction", "MagicResistReduction", "TechPowerReduction", "OutgoingDamagePenaltyPercent",
            "SlowPercent", "MovementSpeedSlow", "FireRateSlow", "MaxSlowPercent"}


def value(v: dict) -> float:
    try:
        return float(str(v.get("value", "0")).rstrip("ms%"))
    except ValueError:
        return 0.0


def main() -> None:
    items = requests.get(API, timeout=60).json()
    buys = dict(duckdb.sql("SELECT item_id, count(*) FROM 'data/states/purchase/*.parquet' GROUP BY 1").fetchall())
    unused = []
    rows = []
    for it in items:
        if it.get("type") != "upgrade" or not it.get("shopable"):
            continue
        if it.get("item_tier") in (1, 2, 3, 4) and buys.get(it["id"], 0) < MIN_BUYS:
            unused.append(it["name"])
            continue
        props = it.get("properties") or {}
        row = {"item_id": it["id"], "name": it["name"], "slot": it.get("item_slot_type"),
               "tier": it.get("item_tier"), "cost": it.get("cost"), "active": int(bool(it.get("is_active_item")))}
        for tag, keys in RULES.items():
            row[tag] = int(any(k in props and (value(props[k]) != 0 if k in ANY_SIGN else value(props[k]) > 0)
                               for k in keys))
        if any(k in props and value(props[k]) < 0 for k in ("BulletResist", "TechResist")):
            row["shred"] = 1
        add, rem = OVERRIDES.get(it["name"], ((), ()))
        for t in add:
            row[t] = 1
        for t in rem:
            row[t] = 0
        rows.append(row)
    df = pd.DataFrame(rows).sort_values(["slot", "tier", "name"])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT, index=False)
    print(f"{len(df)} předmětů -> {OUT}; vynecháno {len(unused)} nekupovaných: {', '.join(unused[:8])}")
    bare = df.loc[df[list(RULES)].sum(axis=1) == 0, "name"].tolist()
    print(f"bez tagu (zkontrolovat RULES): {', '.join(bare) or 'nic'}")
    for tag in RULES:
        names = df.loc[df[tag] == 1, "name"].tolist()
        print(f"{tag} ({len(names)}): {', '.join(names)}")


if __name__ == "__main__":
    main()
