"""Fáze 1 živého poradce: kontext každého nákupu (pro kontextové WPA, viz PLAN_LIVE.md).

Pro každý nákup shop předmětu spočítá stav zápasu v čase t = t_buy − 1 z pohledu kupujícího. Bere jen
veličiny, které jdou získat i z živého přenosu (net worth, K/D/A, poškození, vlastněné předměty hráčů):

- kupující: podíl na net worth týmu, K/D/A, level, vlastněné předměty a útrata po slotech,
- hrozby: nejbohatší nepřítel (hrdina, podíl na net worth nepřátel, poměr k net worth kupujícího),
  nejvíc zabíjející nepřítel a nepřítel s největším poškozením za posledních ~5 min,
- typ poškození: útrata nepřátel (a spojenců) za předměty weapon / spirit / vitality, které mají v ruce,
- předměty nepřátel podle tagů (data/tags/items.csv): útrata za předměty v ruce s tagem sustain, cc,
  anti_heal, anti_cc, shred, bullet_resist, spirit_resist, barrier, invis (sloupce en_tg_<tag>),
- složení: seznam hrdinů spojenců a nepřátel.

Net worth se lineárně interpoluje mezi snímky `stats.*` (stejně jako v src/state.py). K/D/A, level a
poškození se berou z posledního snímku ≤ t, aby rysy neviděly do budoucnosti.

    python scripts/build_context.py "data/raw/*.parquet"

Výstup: data/context/<vstup>.parquet, klíč (match_id, account_id, item_id, t_buy); `t` = t_buy − 1
odpovídá sloupci `t` v data/purchase_wp.
"""
from __future__ import annotations

import glob
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import duckdb  # noqa: E402

import lake  # noqa: E402

OUT = pathlib.Path("data/context")
RECENT_S = 300   # okno „posledních ~5 min“ pro poškození
SLOTS = ("weapon", "spirit", "vitality")
TAGS = ("sustain", "cc", "anti_heal", "anti_cc", "shred", "bullet_resist", "spirit_resist", "barrier", "invis")
TAGS_CSV = pathlib.Path("data/tags/items.csv")


def build_chunk(src: str, out: pathlib.Path, memory: str = "8GB", threads: int = 6,
                buyers: str | None = None) -> tuple[int, int]:
    """`buyers`: parquet s (match_id, account_id); kontext se pak počítá jen pro nákupy těchto hráčů."""
    con = duckdb.connect()
    con.execute(f"SET memory_limit='{memory}'; SET threads={threads}; SET temp_directory='data/duckdb_tmp'; "
                "SET preserve_insertion_order=false")
    con.execute("INSTALL httpfs; LOAD httpfs;")
    lake.create_views(con)
    con.execute("CREATE TABLE it AS SELECT id, type, item_slot_type slot, item_tier tier, cost FROM assets.items")
    con.execute(f"CREATE TABLE tg AS SELECT item_id, {', '.join(TAGS)} FROM read_csv('{TAGS_CSV.as_posix()}')")
    con.execute(f"CREATE VIEW raw AS SELECT * FROM '{src}'")
    con.execute("CREATE TABLE matches AS SELECT match_id FROM raw GROUP BY 1 HAVING count(*) = 12")
    con.execute("""
    CREATE TABLE pl AS
    SELECT r.match_id, r.account_id, r.team, r.hero_id FROM raw r SEMI JOIN matches m USING (match_id)
    """)

    # všechny nákupy shop předmětů (s prodejem / spotřebou jako komponenta)
    con.execute(f"""
    CREATE TABLE buys AS
    SELECT r.match_id, r.account_id, x[1]::INT t_buy, x[2]::INT sold, x[3]::UINTEGER item_id,
           i.slot, i.tier, i.cost::BIGINT cost, {", ".join(f"coalesce(tg.{t}, 0) tg_{t}" for t in TAGS)}
    FROM raw r SEMI JOIN matches m USING (match_id),
         unnest(list_zip(r."items.game_time_s", r."items.sold_time_s", r."items.item_id")) AS u(x)
    JOIN it i ON i.id = x[3] AND i.type = 'upgrade'
    LEFT JOIN tg ON tg.item_id = i.id
    WHERE x[1] > 0
    """)
    con.execute("""
    CREATE TABLE q AS
    SELECT row_number() OVER () qid, b.match_id, b.account_id, p.team, p.hero_id, b.item_id, b.t_buy,
           b.t_buy - 1 AS t
    FROM buys b JOIN pl p USING (match_id, account_id)
    """ + (f"SEMI JOIN '{buyers}' USING (match_id, account_id)" if buyers else ""))

    # snímky po hráčích (+ nulový snímek v t = 0)
    con.execute("""
    CREATE TABLE snaps AS
    SELECT r.match_id, r.account_id, unnest(r."stats.time_stamp_s")::INT ts,
           unnest(r."stats.net_worth")::DOUBLE nw, unnest(r."stats.kills")::INT k,
           unnest(r."stats.deaths")::INT d, unnest(r."stats.assists")::INT a,
           unnest(r."stats.level")::INT lvl, unnest(r."stats.player_damage")::DOUBLE dmg
    FROM raw r SEMI JOIN matches m USING (match_id)
    UNION ALL
    SELECT match_id, account_id, 0, 0, 0, 0, 0, 0, 0 FROM pl
    """)

    # kumulativní útrata po slotech za předměty v ruce (nákup +, prodej / spotřeba −)
    con.execute(f"""
    CREATE TABLE spend AS
    WITH ev AS (
      SELECT match_id, account_id, t_buy t, slot, cost c, {", ".join(f"tg_{t}" for t in TAGS)} FROM buys
      UNION ALL
      SELECT match_id, account_id, sold, slot, -cost, {", ".join(f"tg_{t}" for t in TAGS)} FROM buys WHERE sold > 0
    ), g AS (
      SELECT match_id, account_id, t,
             {", ".join(f"sum(CASE WHEN slot='{s}' THEN c ELSE 0 END) d_{s}" for s in SLOTS)},
             {", ".join(f"sum(c * tg_{t}) d_{t}" for t in TAGS)}
      FROM ev GROUP BY ALL
    )
    SELECT match_id, account_id, t, {", ".join(f"sum(d_{s}) OVER w AS sp_{s}" for s in SLOTS + TAGS)}
    FROM g WINDOW w AS (PARTITION BY match_id, account_id ORDER BY t ROWS UNBOUNDED PRECEDING)
    """)

    # stav každého z 12 hráčů v čase každého nákupu
    con.execute(f"""
    CREATE TABLE ps AS
    WITH qp AS (
      SELECT q.qid, q.match_id, q.t, q.team buyer_team, q.account_id buyer, p.account_id, p.team, p.hero_id
      FROM q JOIN pl p USING (match_id)
    ), a AS (
      SELECT qp.*, s.ts p_ts, s.nw p_nw, s.k, s.d, s.a, s.lvl, s.dmg
      FROM qp ASOF JOIN snaps s ON qp.match_id = s.match_id AND qp.account_id = s.account_id AND qp.t >= s.ts
    ), b AS (
      SELECT a.*, n.ts n_ts, n.nw n_nw
      FROM a ASOF LEFT JOIN snaps n ON a.match_id = n.match_id AND a.account_id = n.account_id AND a.t <= n.ts
    ), c AS (
      SELECT b.*, o.dmg dmg_old
      FROM b ASOF LEFT JOIN snaps o
        ON b.match_id = o.match_id AND b.account_id = o.account_id AND b.t - {RECENT_S} >= o.ts
    )
    SELECT c.qid, c.account_id, c.hero_id, (c.team = c.buyer_team) ally, (c.account_id = c.buyer) me,
           CASE WHEN c.n_ts IS NULL OR c.n_ts = c.p_ts THEN c.p_nw
                ELSE c.p_nw + (c.t - c.p_ts)::DOUBLE / (c.n_ts - c.p_ts) * (c.n_nw - c.p_nw) END AS nw,
           c.k, c.d, c.a, c.lvl, c.dmg - coalesce(c.dmg_old, 0) AS dmg_recent,
           {", ".join(f"coalesce(sp.sp_{s}, 0) sp_{s}" for s in SLOTS + TAGS)}
    FROM c ASOF LEFT JOIN spend sp ON c.match_id = sp.match_id AND c.account_id = sp.account_id AND c.t >= sp.t
    """)

    # vlastněné předměty kupujícího v čase t (komponenty pro upgrade, obsazené sloty)
    con.execute("""
    CREATE TABLE owned AS
    SELECT q.qid, list(b.item_id ORDER BY b.t_buy) owned_items, count(b.item_id) n_owned
    FROM q JOIN buys b ON b.match_id = q.match_id AND b.account_id = q.account_id
                        AND b.t_buy <= q.t AND (b.sold = 0 OR b.sold > q.t)
    GROUP BY q.qid
    """)

    def ratio(a: str, b: str) -> str:
        return f"CASE WHEN ({b}) > 0 THEN ({a}) / ({b}) END"

    en_sp = " + ".join(f"en_sp_{s}" for s in SLOTS)
    al_sp = " + ".join(f"al_sp_{s}" for s in SLOTS)
    con.execute(f"""
    COPY (
      WITH agg AS (
        SELECT qid,
          max(CASE WHEN me THEN nw END) my_nw,
          max(CASE WHEN me THEN k END) my_k, max(CASE WHEN me THEN d END) my_d,
          max(CASE WHEN me THEN a END) my_a, max(CASE WHEN me THEN lvl END) my_lvl,
          {", ".join(f"max(CASE WHEN me THEN sp_{s} END) my_sp_{s}" for s in SLOTS)},
          sum(CASE WHEN ally THEN nw END) al_nw, sum(CASE WHEN NOT ally THEN nw END) en_nw,
          {", ".join(f"sum(CASE WHEN ally THEN sp_{s} END) al_sp_{s}, sum(CASE WHEN NOT ally THEN sp_{s} END) en_sp_{s}" for s in SLOTS)},
          sum(CASE WHEN NOT ally THEN dmg_recent END) en_dmg_recent,
          {", ".join(f"sum(CASE WHEN NOT ally THEN sp_{t} END) en_tg_{t}" for t in TAGS)},
          arg_max(hero_id, nw) FILTER (WHERE NOT ally) top_nw_hero,
          max(nw) FILTER (WHERE NOT ally) top_nw,
          arg_max(hero_id, k) FILTER (WHERE NOT ally) top_k_hero,
          max(k) FILTER (WHERE NOT ally) top_k,
          arg_max(hero_id, dmg_recent) FILTER (WHERE NOT ally) top_dmg_hero,
          max(dmg_recent) FILTER (WHERE NOT ally) top_dmg,
          list(hero_id ORDER BY hero_id) FILTER (WHERE ally AND NOT me) ally_heroes,
          list(hero_id ORDER BY hero_id) FILTER (WHERE NOT ally) enemy_heroes
        FROM ps GROUP BY qid
      )
      SELECT q.match_id, q.account_id, q.team, q.hero_id, q.item_id, q.t_buy, q.t,
             a.my_nw, {ratio('a.my_nw', 'a.al_nw')} my_nw_share, {ratio('a.my_nw', 'a.top_nw')} my_vs_top_nw,
             a.my_k, a.my_d, a.my_a, a.my_lvl,
             {", ".join(f"a.my_sp_{s}" for s in SLOTS)},
             coalesce(o.n_owned, 0) n_owned, coalesce(o.owned_items, []) owned_items,
             a.al_nw, a.en_nw,
             a.top_nw_hero, {ratio('a.top_nw', 'a.en_nw')} top_nw_share,
             a.top_k_hero, a.top_k,
             a.top_dmg_hero, {ratio('a.top_dmg', 'a.en_dmg_recent')} top_dmg_share,
             {", ".join(f"a.en_sp_{s}, {ratio(f'a.en_sp_{s}', en_sp)} en_{s}_share" for s in SLOTS)},
             {", ".join(f"{ratio(f'a.al_sp_{s}', al_sp)} al_{s}_share" for s in SLOTS)},
             {", ".join(f"a.en_tg_{t}" for t in TAGS)},
             a.ally_heroes, a.enemy_heroes
      FROM q JOIN agg a USING (qid) LEFT JOIN owned o USING (qid)
    ) TO '{out.with_suffix(".tmp").as_posix()}' (FORMAT parquet)
    """)
    n_m = con.execute("SELECT count(*) FROM matches").fetchall()[0][0]
    n_q = con.execute("SELECT count(*) FROM q").fetchall()[0][0]
    con.close()
    out.with_suffix(".tmp").replace(out)
    return n_m, n_q


def main() -> None:
    pattern = sys.argv[1] if len(sys.argv) > 1 else "data/raw/*.parquet"
    files = sorted(glob.glob(pattern))
    if not files:
        sys.exit(f"žádné vstupní soubory pro {pattern}")
    OUT.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    for i, f in enumerate(files):
        out = OUT / f"{pathlib.Path(f).stem}.parquet"
        if out.exists():
            print(f"[{i + 1}/{len(files)}] {out.name}: hotovo dříve, přeskakuji")
            continue
        n_m, n_q = build_chunk(f, out)
        print(f"[{i + 1}/{len(files)}] {out.name}: {n_m:,} zápasů, {n_q:,} nákupů ({time.time() - t0:.0f} s)",
              flush=True)


if __name__ == "__main__":
    main()
