# deadlock-items-wpa

Hodnocení předmětů v Deadlocku metrikou **WPA (Win Probability Added)** místo surového winrate.
Metodika podle P. Jalovaara, *Win probability estimation for strategic decision-making in esports* (Aalto, 2024),
na které staví coachless.gg (League of Legends):

```
WPA = WR − průměrná pravděpodobnost výhry těsně před nákupem (Pre-Buy WP)
```

- **Prezentace:** interaktivní stránka (soukromý artefakt na claude.ai) – zdroj v [dashboard/index.html](dashboard/index.html), data z `scripts/export_dashboard.py`
- [PLAN.md](PLAN.md) – celkový plán (fáze 0–6)
- [reports/eda_2026-12-03.md](reports/eda_2026-12-03.md) – první průzkum dat
- [reports/state_reconstruction_2026-12-03.md](reports/state_reconstruction_2026-12-03.md) – rekonstrukce stavu hry, baseline model WP a první WPA
- [reports/crossfit_2026-12-03.md](reports/crossfit_2026-12-03.md) – **hlavní výsledky**: cross-fitting na 264k zápasech, WPA všech předmětů, srovnání s deadlock-api
- [reports/hero_wpa_2026-12-03.md](reports/hero_wpa_2026-12-03.md) – **WPA po hrdinech** (shrinkage) a hrdinové přímo v modelu WP (shoda s deadlock-api Spearman 0,92)
- [reports/placebo_2026-12-04.md](reports/placebo_2026-12-04.md) – placebo testy: zkreslení modelu ≤ 0,35 pb (~2 % rozptylu WPA), SE správné
- [reports/skill_2026-12-04.md](reports/skill_2026-12-04.md) – vliv skillu hráče: neprojevuje se (matchmaking), ≤ 0,19 pb; souhrn validace
- [reports/wpa_items_hero_adjusted.csv](reports/wpa_items_hero_adjusted.csv) – doporučené celkové WPA předmětů (očištěné o hrdiny), [reports/hero_wpa.csv](reports/hero_wpa.csv) – WPA hrdina × předmět

## Živý poradce během hry

Plán a výsledky: [PLAN_LIVE.md](PLAN_LIVE.md), reporty fází 0–4 v `reports/live_phase*.md`.

1. Ve Steamu: Deadlock → Vlastnosti → Spouštěcí volby: `-condebug` (jednou, pak restart hry).
2. Jednou zapnout spouštěč, který pak naběhne po každém přihlášení do Windows (`--uninstall` ho zruší):
   ```bash
   .venv/Scripts/python scripts/advisor_service.py --install
   ```
   Nebo bez běhu na pozadí, jen spolu s hrou: místo `--install` dát do spouštěcích voleb ve Steamu (místo samotného
   `-condebug`) následující řádek s celými cestami. Spouštěč skončí asi 15 s po hře. Po přesunu projektu je nutné cesty
   opravit, jinak se hra ze Steamu nespustí.
   ```
   "C:\cesta\deadlock_items\.venv\Scripts\pythonw.exe" "C:\cesta\deadlock_items\scripts\advisor_service.py" --game %command% -condebug
   ```
3. Při hře otevřít http://localhost:8765, z telefonu ve stejné Wi-Fi http://<IP počítače>:8765 (Windows se může zeptat na
   povolení ve firewallu). Tím se poradce sám zapne, i uprostřed zápasu. Vypne se 10 min po zavření stránky
   (rozběhnutý zápas doběhne) nebo po vypnutí hry.

Spouštěč si také zapisuje vaše zápasy a po dohrání stahuje jejich data do `data/postgame/` (jen místně, základ pro rozbor
po zápase, viz [PLAN_POSTGAME.md](PLAN_POSTGAME.md)). Přehled: `.venv/Scripts/python scripts/postgame.py`.
Rozbor nákupů se po hře sám objeví na stránce v záložce **Poslední zápas**. Bez spuštěné hry ho otevřete v souboru
`data/postgame/rozbor.html`, v konzoli `.venv/Scripts/python scripts/analyze_match.py [číslo zápasu]`. Po novém patchi
nejdřív `scripts/build_postgame_ref.py` ([report](reports/postgame_phaseB_2026-12-23.md)).

Záložka **Můj build** skládá build z vašich obvyklých nákupů a od 5 her s hrdinou navrhuje nejvýš 2 výměny,
které jdou přijmout, odmítnout i vrátit ([report](reports/postgame_phaseD_2026-12-23.md)). Do hry se nic nezapisuje.
Poradce během zápasu předměty z buildu označí a po patchi se návrhy přepočítají v denní aktualizaci.

Záložka Živě ukazuje soupeře na vaší lince a **Build na tento zápas**: další nákupy s nejlepším odhadem proti šesti nepřátelům za
souly podle vašeho tempa. V záložce Můj build jde totéž spočítat i mimo zápas výběrem hrdiny a soupeřů. Jak to počítá a co
z toho je ověřené: [report](reports/matchup_2026-12-23.md), postup [PLAN_MATCHUP.md](PLAN_MATCHUP.md). Vlastní starší hry
do osobní zkušenosti jednou stáhne `scripts/own_history.py` (~35 min, číslo účtu nikam neposílá), pak už je doplňuje denní aktualizace.

Ručně bez spouštěče: `.venv/Scripts/python scripts/live_advisor.py` (nejdřív spouštěč vypnout, používá stejný port).

Poradce sám najde zápas v `console.log`, čte veřejný divácký přenos přes deadlock-api (zpoždění ~2 min, nic nečte z paměti
hry) a každých 10 s přepočítá doporučení. `--demo` ukáže cizí běžící zápas z top 200 (test bez vlastní hry). `--top-n 6` = počet předmětů v tieru, `--pro-weight 0.16`
= váha volby top hráčů (0 vypne).

Před prvním spuštěním (a po přepočtu WPA) je potřeba vytvořit modely:

```bash
python scripts/build_context.py "data/raw/*.parquet"   # kontext nákupů (~45 min)
python scripts/build_item_tags.py; python scripts/build_hero_tags.py
python scripts/context_model.py                          # kontextový model + backtest (~15 min)
python scripts/build_live_models.py                      # živý model WP + referenční kontext
python scripts/build_pro_counters.py                     # co top hráči (Ascendant+) kupují proti kterým hrdinům (~5 min)
python scripts/build_pro_counters.py --source players    # volitelně: jen hráči Ascendant/Eternus (~10 h, lze navázat)
python scripts/build_matchups.py; python scripts/build_plan_data.py   # vliv soupeřů a podklady plánovače (~1,5 min)
python scripts/personal_model.py                         # vlastní zkušenost (po own_history.py)
python scripts/test_advisor_parity.py                    # rysy poradce = rysy tréninku
```

## Automatický přepočet

Po patchi obnoví i předměty a modely živého poradce (`scripts/refresh_models.py`, s kontrolou před nasazením).

`scripts/update_pipeline.py` denně (naplánovaný úkol v aplikaci Claude, 5:00) zjistí ze Steam News nejnovější update hry,
vybere okno dat od posledního updatu, po kterém je aspoň 200 tisíc zápasů, stáhne nové soubory z data lake, přepočítá
celou pipeline, commitne reporty a připraví data stránky; úkol je pak nahraje na stránku. Stav je v `data/pipeline_state.json`.

Okno končí dalším updatem, aby se nemíchaly verze hry. Za update se počítají:

- oznámení Valve s tagem `patchnotes`,
- updaty bez patch notes z `config/extra_updates.json` (ručně, např. sváteční event 10. 12. 2026),
- automaticky změna `compat_version` běžících zápasů (`/v1/matches/active`, historie v `data/version_history.json`).
  Hranicí je oznámení Valve, které změnu provázelo. Změna bez oznámení se jen zaloguje, aby drobné hotfixy okno nedrobily.

```bash
python scripts/update_pipeline.py --dry-run     # jen ukáže okno a soubory
python scripts/update_pipeline.py --push        # přepočet + commit/push reportů
```

## Spuštění

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt        # Windows (Linux/mac: .venv/bin/pip)

# hlavní pipeline (~1–2 h stahování, ~10 min stavy, ~17 min model)
python scripts/ingest_sample.py --since 2026-11-26T17:22:00Z --every 3 --out data/raw   # každý 3. hodinový soubor
python scripts/build_states.py "data/raw/*.parquet"   # stav hry pro nákupy + tréninkové vzorky (po souborech)
python scripts/validate_states.py                      # kontroly rekonstrukce (poslední zpracovaný soubor)
python scripts/crossfit_wpa.py                         # 5-fold model WP, kalibrace, WPA -> reports/wpa_items.csv
python scripts/compare_deadlock_api.py                 # srovnání s /v1/analytics/item-wpa-stats
python scripts/placebo_wpa.py                           # placebo testy (zkreslení, standardní chyby)
python scripts/skill_wpa.py                             # vliv skillu hráče mimo model
python scripts/hero_wpa.py                              # WPA po hrdinech + celkové WPA očištěné o hrdiny
python scripts/compare_deadlock_api.py --ours reports/wpa_items_hero_adjusted.csv --suffix _hero_adjusted
python scripts/export_dashboard.py                      # data pro prezentační stránku -> data/dashboard/*.json

# rychlý vzorek / starší kroky
python scripts/ingest_sample.py --since 2026-11-30T15:24:00Z --files 2 --out data/sample.parquet
python scripts/build_purchases.py data/sample.parquet data/purchases_raw.parquet
python scripts/eda_quick_wpa.py data/sample.parquet data/purchases_raw.parquet
python scripts/baseline_wpa.py                         # baseline 80/20
```

Data: veřejné datové jezero [deadlock-api](https://deadlock-api.com/data-dumps) (DuckDB nad parquet přes HTTP).
Složka `data/` není verzovaná.
