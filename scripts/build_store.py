"""Uložené vlastní buildy (data/postgame/builds.json) a akce ze stránky: přijmout, odmítnout, vrátit verzi.

Jen standardní knihovna, používá to spouštěč. Buildy a návrhy počítá scripts/analyze_match.py.
"""
from __future__ import annotations

import json
import msvcrt
import os
import pathlib
import time

DIR = pathlib.Path(__file__).resolve().parents[1] / "data/postgame"


class BuildError(ValueError):
    """Chyba s textem pro uživatele."""


class Builds:
    """with Builds() as b: b.data[...] – pod zámkem, uloží se při úspěšném konci."""

    def __init__(self, folder: pathlib.Path = DIR):
        self.path = folder / "builds.json"

    def __enter__(self) -> "Builds":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = self.path.with_suffix(".lock").open("a+b")
        self.lock.seek(0)
        msvcrt.locking(self.lock.fileno(), msvcrt.LK_LOCK, 1)   # čeká nejvýš ~10 s
        self.data: dict[str, dict] = load(self.path)
        return self

    def __exit__(self, kind, *exc) -> None:
        try:
            if kind is None:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, self.path)
        finally:
            self.lock.seek(0)
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
            self.lock.close()


def load(path: pathlib.Path = DIR / "builds.json") -> dict[str, dict]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def items(h: dict) -> list[int]:
    return h["versions"][-1]["items"]


def add_version(h: dict, new: list[int], note: str) -> None:
    h["versions"].append({"v": h["versions"][-1]["v"] + 1, "at": time.time(), "items": new, "note": note})


def block(h: dict, gone: list[int], back: list[int]) -> None:
    """Výměna gone → back se pár her nenavrhne (délka: builds.REJECT_GAMES), aby se build nepřehazoval tam a zpět."""
    h["rejected"] += [{"item": i, "alt": j, "games": h["total"]} for i in gone for j in back]


def act(h: dict, action: str, body: dict) -> None:
    """Provede akci na buildu jednoho hrdiny. Návrh se hledá mezi uloženými, stránka nemůže vložit nic jiného."""
    if action == "revert":
        old = next((v for v in h["versions"] if v["v"] == body.get("v")), None)
        if old is None:
            raise BuildError("tahle verze neexistuje")
        if old["items"] != items(h):
            cur = items(h)
            block(h, [i for i in old["items"] if i not in cur], [i for i in cur if i not in old["items"]])
            add_version(h, list(old["items"]), f"návrat k verzi {old['v']}")
        h["suggestions"] = []   # patřily k jinému buildu; nové spočítá příští rozbor
        return
    s = next((s for s in h["suggestions"] if (s["item"], s["alt"]) == (body.get("item"), body.get("alt"))), None)
    if s is None:
        raise BuildError("tenhle návrh už neplatí")
    if action == "accept":
        cur = items(h)
        if s["item"] not in cur or s["alt"] in cur:
            raise BuildError("build se mezitím změnil")
        h["info"][str(s["alt"])] = s["alt_info"]
        block(h, [s["alt"]], [s["item"]])
        add_version(h, [s["alt"] if i == s["item"] else i for i in cur], f"{s['item_name']} → {s['alt_name']}")
    elif action == "reject":
        block(h, [s["item"]], [s["alt"]])
    else:
        raise BuildError("neznámá akce")
    h["suggestions"] = [x for x in h["suggestions"] if x is not s]
