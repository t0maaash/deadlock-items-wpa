"""Připojení k veřejnému datovému jezeru deadlock-api (vortex přes HTTP, DuckDB).

Manifest: https://data.deadlock-api.com/v2/manifest.json
Tabulka `match_player` je hodinově inkrementální (~2300 souborů, ~800 GB),
proto se vždy pracuje jen s vybranými soubory a sloupci.
"""
from __future__ import annotations

import functools

import duckdb
import requests

MANIFEST_URL = "https://data.deadlock-api.com/v2/manifest.json"
ASSETS = ("assets.items", "assets.heroes")   # jen používané: pohled se při založení ptá API a výpadek zastaví přepočet


@functools.lru_cache(maxsize=1)
def manifest() -> dict:
    r = requests.get(MANIFEST_URL, timeout=60)
    r.raise_for_status()
    return r.json()


def table_files(table: str) -> list[dict]:
    """Soubory tabulky aktuální generace (dicty s klíči key, rows, size, ...)."""
    m = manifest()
    t = m["tables"][table]
    gen = t.get("generation", 0)
    return [f for f in t["files"] if t["policy"] == "snapshot" or f.get("generation", 0) == gen]


def file_url(f: dict) -> str:
    return f"{manifest()['public_url']}/{f['key']}"


def connect(threads: int | None = None) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs; INSTALL vortex; LOAD vortex;")
    if threads:
        con.execute(f"SET threads={threads}")
    return con


def create_views(con: duckdb.DuckDBPyConnection, match_player_files: list[dict] | None = None) -> None:
    """Vytvoří view `match_player` (jen nad zadanými soubory) a asset views (ASSETS)."""
    m = manifest()
    if match_player_files is not None:
        urls = [file_url(f) for f in match_player_files]
        con.execute(
            f"CREATE OR REPLACE VIEW match_player AS SELECT * FROM read_vortex({urls!r})"
        )
    for name, view in m.get("views", {}).items():
        if name not in ASSETS:
            continue
        con.execute(f"CREATE SCHEMA IF NOT EXISTS {name.split('.')[0]}")
        con.execute(f"CREATE OR REPLACE VIEW {name} AS {view['sql']}")
