# deadlock-items-wpa

Hodnocení předmětů v Deadlocku metrikou **WPA (Win Probability Added)** místo surového winrate.
Metodika podle P. Jalovaara, *Win probability estimation for strategic decision-making in esports* (Aalto, 2024),
na které staví coachless.gg (League of Legends):

```
WPA = WR − průměrná pravděpodobnost výhry těsně před nákupem (Pre-Buy WP)
```

- [PLAN.md](PLAN.md) – celkový plán (fáze 0–6)
- [reports/eda_2026-12-03.md](reports/eda_2026-12-03.md) – první průzkum dat
- [reports/state_reconstruction_2026-12-03.md](reports/state_reconstruction_2026-12-03.md) – rekonstrukce stavu hry, baseline model WP a první WPA

## Spuštění

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt        # Windows (Linux/mac: .venv/bin/pip)
python scripts/ingest_sample.py --since 2026-11-30T15:24:00Z --files 2 --out data/sample.parquet
python scripts/build_purchases.py data/sample.parquet data/purchases_raw.parquet
python scripts/eda_quick_wpa.py data/sample.parquet data/purchases_raw.parquet
python scripts/build_states.py data/sample.parquet     # stav hry pro nákupy + tréninkové vzorky
python scripts/validate_states.py
python scripts/baseline_wpa.py                         # baseline model WP + WPA předmětů
```

Data: veřejné datové jezero [deadlock-api](https://deadlock-api.com/data-dumps) (DuckDB nad parquet přes HTTP).
Složka `data/` není verzovaná.
