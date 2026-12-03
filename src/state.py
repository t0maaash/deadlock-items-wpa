"""Rekonstrukce stavu hry v libovolném čase t (fáze 2.3).

Stav se počítá z pohledu Team0 a pak se převádí na pohled libovolného týmu ("own" vs "enemy").

Zdroje a přesnost:
- net worth: jen snímky `stats.*` (3/6/9/12/15 min, pak po 5 min + konec) -> lineární interpolace,
- kills / počet mrtvých: `death_details` (přesné časy, délka smrti),
- hodnota předmětů v ruce: nákupy shop předmětů × cost, odečteno při prodeji / spotřebě jako komponenta,
- objektivy: `objectives.*` (team = vlastník, destroyed_time_s = 0 -> nezničen),
- mid boss: `mid_boss.*` (team_claimed = kdo sebral rejuvenator).

Všechny výpočty běží v DuckDB přes kumulativní součty událostí + ASOF JOIN, takže škálují lineárně.
"""
from __future__ import annotations

import duckdb

OBJ_GROUPS = {
    "t1": "Tier1%",            # Guardians
    "t2": "Tier2%",            # Walkers
    "bb": "BarrackBoss%",      # Base Guardians
    "sg": "TitanShieldGenerator%",  # Shrines
    "ti": "Titan",             # Patron
}

# Sloupce kumulativních čítačů (z pohledu Team0: suffix 0 = Team0, 1 = Team1).
_COUNTERS = (
    ["kills0", "kills1", "dead0", "dead1", "items0", "items1", "mid0", "mid1"]
    + [f"obj_{g}{k}" for g in OBJ_GROUPS for k in (0, 1)]
)


def load_match_tables(con: duckdb.DuckDBPyConnection, sample_path: str, items_table: str = "it") -> None:
    """Z parquetu hráč×zápas vytvoří pomocné tabulky: matches, snaps, events, mid_claims.

    `items_table` musí obsahovat (id, type, cost) – typicky z `assets.items`.
    """
    con.execute(f"CREATE OR REPLACE VIEW raw AS SELECT * FROM '{sample_path}'")

    # Jen kompletní zápasy 6v6.
    con.execute("""
    CREATE OR REPLACE TABLE matches AS
    SELECT match_id,
           any_value(duration_s)::INT duration_s,
           any_value(winning_team) winning_team,
           any_value(match_mode) match_mode,
           any_value(average_badge_team0) badge0,
           any_value(average_badge_team1) badge1,
           any_value(average_badge) badge
    FROM raw GROUP BY match_id HAVING count(*) = 12
    """)

    # Net worth týmů ve snímcích (+ syntetický snímek t=0 s nulou).
    con.execute("""
    CREATE OR REPLACE TABLE snaps AS
    WITH x AS (
      SELECT r.match_id, r.team, unnest(r."stats.time_stamp_s")::INT ts, unnest(r."stats.net_worth")::BIGINT nw
      FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id
    )
    SELECT match_id, ts,
           sum(CASE WHEN team='Team0' THEN nw ELSE 0 END) nw0,
           sum(CASE WHEN team='Team1' THEN nw ELSE 0 END) nw1
    FROM x GROUP BY ALL
    UNION ALL
    SELECT match_id, 0, 0, 0 FROM matches
    """)

    obj_cases = ",\n".join(
        f"CASE WHEN o[1] LIKE '{pat}' AND o[2]='Team1' THEN 1 ELSE 0 END AS obj_{g}0,\n"
        f"       CASE WHEN o[1] LIKE '{pat}' AND o[2]='Team0' THEN 1 ELSE 0 END AS obj_{g}1"
        for g, pat in OBJ_GROUPS.items()
    )
    zero_obj = ", ".join(f"0 obj_{g}0, 0 obj_{g}1" for g in OBJ_GROUPS)

    con.execute(f"""
    CREATE OR REPLACE TABLE events AS
    WITH
    deaths0 AS (
      SELECT r.match_id, r.account_id, r.team, d[1]::INT t, d[2]::INT dur
      FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id,
           unnest(list_zip(r."death_details.game_time_s", r."death_details.death_duration_s")) AS u(d)
    ),
    deaths AS (   -- smrt hráče = kill pro druhý tým; mrtvý od t do respawnu (max. do jeho další smrti, ~0,3 % překryvů)
      SELECT match_id, team, t,
             least(dur, coalesce(lead(t) OVER (PARTITION BY match_id, account_id ORDER BY t) - t, dur)) AS dur
      FROM deaths0
    ),
    buys AS (
      SELECT r.match_id, r.team, x[1]::INT t, x[2]::INT sold, i.cost::BIGINT cost
      FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id,
           unnest(list_zip(r."items.game_time_s", r."items.sold_time_s", r."items.item_id")) AS u(x)
      JOIN {items_table} i ON i.id = x[3] AND i.type = 'upgrade'
    ),
    objs AS (
      SELECT match_id, o[3]::INT t, {obj_cases}
      FROM (SELECT DISTINCT ON (r.match_id) r.match_id,
                   list_zip(r."objectives.team_objective", r."objectives.team", r."objectives.destroyed_time_s") z
            FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id),
           unnest(z) AS u(o)
      WHERE o[3] > 0
    ),
    mids AS (
      SELECT match_id, x[2]::INT t, (x[1]='Team0')::INT mid0, (x[1]='Team1')::INT mid1
      FROM (SELECT DISTINCT ON (r.match_id) r.match_id,
                   list_zip(r."mid_boss.team_claimed", r."mid_boss.destroyed_time_s") z
            FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id),
           unnest(z) AS u(x)
    ),
    ev AS (
      -- kills
      SELECT match_id, t, (team='Team1')::INT kills0, (team='Team0')::INT kills1,
             (team='Team0')::INT dead0, (team='Team1')::INT dead1, 0 items0, 0 items1, 0 mid0, 0 mid1, {zero_obj}
      FROM deaths
      UNION ALL  -- respawn
      SELECT match_id, t + dur, 0, 0, -(team='Team0')::INT, -(team='Team1')::INT, 0, 0, 0, 0, {zero_obj}
      FROM deaths
      UNION ALL  -- nákup
      SELECT match_id, t, 0, 0, 0, 0, CASE WHEN team='Team0' THEN cost ELSE 0 END,
             CASE WHEN team='Team1' THEN cost ELSE 0 END, 0, 0, {zero_obj}
      FROM buys
      UNION ALL  -- prodej / spotřeba jako komponenta
      SELECT match_id, sold, 0, 0, 0, 0, CASE WHEN team='Team0' THEN -cost ELSE 0 END,
             CASE WHEN team='Team1' THEN -cost ELSE 0 END, 0, 0, {zero_obj}
      FROM buys WHERE sold > 0
      UNION ALL
      SELECT match_id, t, 0, 0, 0, 0, 0, 0, mid0, mid1, {zero_obj} FROM mids
      UNION ALL
      SELECT match_id, t, 0, 0, 0, 0, 0, 0, 0, 0, {", ".join(f"obj_{g}0, obj_{g}1" for g in OBJ_GROUPS)} FROM objs
    ),
    agg AS (
      SELECT match_id, t, {", ".join(f"sum({c}) {c}" for c in _COUNTERS)} FROM ev GROUP BY ALL
    )
    SELECT match_id, t,
           {", ".join(f"sum({c}) OVER w AS {c}" for c in _COUNTERS)}
    FROM agg
    WINDOW w AS (PARTITION BY match_id ORDER BY t ROWS UNBOUNDED PRECEDING)
    """)

    con.execute("""
    CREATE OR REPLACE TABLE mid_claims AS
    SELECT match_id, x[2]::INT t, x[1] team
    FROM (SELECT DISTINCT ON (r.match_id) r.match_id,
                 list_zip(r."mid_boss.team_claimed", r."mid_boss.destroyed_time_s") z
          FROM raw r SEMI JOIN matches m ON m.match_id = r.match_id),
         unnest(z) AS u(x)
    """)


def state_at(con: duckdb.DuckDBPyConnection, queries: str, out_table: str) -> None:
    """Pro tabulku/view `queries` se sloupci (qid, match_id, t) spočítá stav z pohledu Team0.

    Stav je "v čase t včetně" – pro stav těsně před nákupem předej t = čas_nákupu − 1.
    """
    counters = ", ".join(f"coalesce(e.{c}, 0) AS {c}" for c in _COUNTERS)
    con.execute(f"""
    CREATE OR REPLACE TABLE {out_table} AS
    WITH base AS (
      SELECT q.qid, q.match_id, q.t,
             p.ts p_ts, p.nw0 p_nw0, p.nw1 p_nw1
      FROM {queries} q
      ASOF JOIN snaps p ON q.match_id = p.match_id AND q.t >= p.ts
    ),
    nxt AS (
      SELECT b.*, n.ts n_ts, n.nw0 n_nw0, n.nw1 n_nw1
      FROM base b
      ASOF LEFT JOIN snaps n ON b.match_id = n.match_id AND b.t <= n.ts
    ),
    interp AS (
      SELECT *,
        CASE WHEN n_ts IS NULL OR n_ts = p_ts THEN 0.0 ELSE (t - p_ts)::DOUBLE / (n_ts - p_ts) END AS a
      FROM nxt
    ),
    mid_last AS (
      SELECT q.qid,
             max(CASE WHEN c.team='Team0' THEN c.t END) last_mid0,
             max(CASE WHEN c.team='Team1' THEN c.t END) last_mid1
      FROM {queries} q JOIN mid_claims c ON c.match_id = q.match_id AND c.t <= q.t
      GROUP BY q.qid
    )
    SELECT i.qid, i.match_id, i.t, m.duration_s, m.winning_team, m.match_mode, m.badge0, m.badge1,
           i.p_nw0 + i.a * (coalesce(i.n_nw0, i.p_nw0) - i.p_nw0) AS nw0,
           i.p_nw1 + i.a * (coalesce(i.n_nw1, i.p_nw1) - i.p_nw1) AS nw1,
           (i.t - i.p_ts) AS since_snap_s,
           {counters},
           least(coalesce(i.t - ml.last_mid0, 9999), 9999) AS since_mid0,
           least(coalesce(i.t - ml.last_mid1, 9999), 9999) AS since_mid1
    FROM interp i
    JOIN matches m USING (match_id)
    ASOF LEFT JOIN events e ON i.match_id = e.match_id AND i.t >= e.t
    LEFT JOIN mid_last ml ON ml.qid = i.qid
    """)


def perspective_sql(state_table: str, team_col: str) -> str:
    """SELECT výraz, který ze stavu (pohled Team0) udělá rysy z pohledu týmu ve sloupci `team_col`.

    Výsledek: own/enemy rysy + `won` (1 = tým z pohledu vyhrál).
    """
    def pair(c0: str, c1: str, name: str) -> str:
        return (f"CASE WHEN {team_col}='Team0' THEN {c0} ELSE {c1} END AS {name}_own, "
                f"CASE WHEN {team_col}='Team0' THEN {c1} ELSE {c0} END AS {name}_enemy")

    parts = [
        pair("s.nw0", "s.nw1", "nw"),
        pair("s.items0", "s.items1", "items"),
        pair("s.kills0", "s.kills1", "kills"),
        pair("s.dead0", "s.dead1", "dead"),
        pair("s.mid0", "s.mid1", "mid"),
        pair("s.since_mid0", "s.since_mid1", "since_mid"),
        pair("s.badge0", "s.badge1", "badge"),
    ] + [pair(f"s.obj_{g}0", f"s.obj_{g}1", f"obj_{g}") for g in OBJ_GROUPS]
    return (
        "s.qid, s.match_id, s.t, s.duration_s, s.match_mode, s.since_snap_s, "
        + ", ".join(parts)
        + f", ({team_col} = s.winning_team)::INT AS won"
    )
