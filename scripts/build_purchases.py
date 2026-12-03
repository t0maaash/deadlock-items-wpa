"""Z tabulky hráč×zápas udělá tabulku nákupů shop předmětů (1 řádek = 1 nákup).

    python scripts/build_purchases.py data/sample.parquet data/purchases_raw.parquet
"""
from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
import lake  # noqa: E402

src, out = sys.argv[1], sys.argv[2]
con = lake.connect()
lake.create_views(con)
con.execute("CREATE TABLE it AS SELECT id, name, type, item_slot_type, item_tier, cost FROM assets.items")
con.execute(f"""
CREATE TABLE p AS
SELECT match_id, account_id, team, hero_id, won, average_badge, match_mode,
       unnest("items.item_id") item_id,
       unnest("items.game_time_s")::INT t,
       unnest("items.sold_time_s")::INT sold,
       unnest("items.flags") flags
FROM '{src}'
""")
con.execute(f"""
COPY (
  SELECT p.*, i.name, i.item_tier tier, i.cost, i.item_slot_type slot
  FROM p JOIN it i ON i.id = p.item_id
  WHERE i.type = 'upgrade'
) TO '{out}' (FORMAT parquet)
""")
print(con.sql(f"SELECT count(*) nakupu, count(DISTINCT match_id) zapasu FROM '{out}'"))
