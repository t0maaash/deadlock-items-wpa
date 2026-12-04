# Plán: WPA (Win Probability Added) pro předměty v Deadlocku

Cíl: pochopit, jak Jalovaara (2024) a coachless.gg počítají „skutečný“ přínos předmětu (WPA), a postavit totéž pro Deadlock.

---

## Stav (2026-12-03)

- [x] Fáze 2 – data (264k zápasů od patche 2026-11-26), rekonstrukce stavu, validace
- [x] Fáze 3 – model WP (HGB, 5-fold cross-fitting, ECE 0,19 %)
- [x] Fáze 4 – WPA varianta B pro všechny předměty, cluster-robustní SE → [reports/crossfit_2026-12-03.md](reports/crossfit_2026-12-03.md)
- [x] WPA po hrdinech se shrinkage + korekce o offset hrdiny → [reports/hero_wpa_2026-12-03.md](reports/hero_wpa_2026-12-03.md)
- [x] Hrdinové přímo v modelu WP (složení týmů, 77 příznaků) – offsety hrdinů ±0,5 pb
- [x] Fáze 5 – srovnání s deadlock-api (Spearman 0,92), placebo testy → [reports/placebo_2026-12-04.md](reports/placebo_2026-12-04.md), skill hráče → [reports/skill_2026-12-04.md](reports/skill_2026-12-04.md)
- [x] Fáze 6 – interaktivní stránka: žebříček s filtrem hrdiny a tieru, win rate vs. WPA, kalibrace a testy ([dashboard/index.html](dashboard/index.html))

## Fáze 0 – Co už víme

**Metoda (Jalovaara 2024, `tjal24a_public.pdf`, kap. 4–5):**

1. Model `w(x)` = kalibrovaná pravděpodobnost výhry týmu ze *stavu hry* x (bez předmětů ve vstupu!).
2. Každý nákup = trojice `d = (a, x, z)`: předmět, stav při nákupu, stav kdy účinek končí (prodej / upgrade / konec hry).
3. `W(d) = w(x)` … počáteční WP = kontext / selection bias.
4. `ΔW(d) = w(z) − w(x)` … win probability added.
5. Průměr přes podobné stavy `X` (hrdina, opponent, čas…): `ΔW_X(a)`, doporuč `argmax`.

**coachless.gg (zjednodušení):** `WPA = WR − průměr(w(x) těsně před nákupem)`, tj. `z` = konec zápasu a `w(z)` = skutečný výsledek (0/1). Model navíc obsahuje skill hráčů a sílu championů. Práh spolehlivosti ~1000 nákupů.

**Deadlock – existující stav (ověřeno 2026‑12‑03):**

- `api.deadlock-api.com` má experimentální endpoint **`/v1/analytics/item-wpa-stats`**. Používá jiný přístup – *stratifikaci*: nákup porovnává s ostatními předměty stejné tier, stejného hrdiny, ve stejném 10min okně a ve stejném koši WP (WP z minuty, net-worth leadu, item-value leadu, objektivů, mrtvých hráčů). Vrací `wpa`, `wpa_low/high`, `standard_error`, shrinkage hero→item, `owned_item_id` (synergie), časový decay.
  → **Použít jako benchmark**, ne ignorovat.
- Surová data: tabulka `match_player` v data lake (`data.deadlock-api.com`, DuckDB/parquet; `/v1/sql` je deprecated). Klíčová pole:
  - výsledek: `won`, `winning_team`, `average_badge_team0/1`, `average_badge`
  - nákupy: `items.game_time_s`, `items.item_id`, `items.upgrade_id`, `items.sold_time_s`, `items.flags`
  - časové snímky: `stats.time_stamp_s`, `stats.net_worth`, `stats.kills/deaths/assists`, `stats.level`, `stats.player_damage`, `stats.player_damage_taken`, `stats.creep_kills`, …
  - objektivy: `objectives.destroyed_time_s`, `objectives.team_objective` (Tier1/Tier2/BarrackBoss/Titan…), `objectives.team`
  - mid boss: `mid_boss.team_killed`, `mid_boss.destroyed_time_s`
  - smrti: `death_details.game_time_s`, `death_details.death_duration_s` (→ kolik hráčů je mrtvých v čase t)
  - `assigned_lane`, `hero_id`, `account_id`, `player_rank_*`

---

## Fáze 1 – Analýza metody do hloubky (1–2 dny)

| # | Úkol | Výstup |
|---|---|---|
| 1.1 | Plný překlad/výpisky kap. 4 a 5 Jalovaary; zapsat rovnice (3)–(10) a předpoklady (Markov, kalibrace, žádný nezměřený confounder). | `notes/metoda.md` |
| 1.2 | Porovnat 3 varianty výpočtu: (A) Jalovaara `w(z)−w(x)`, (B) coachless `WR − mean w(x)`, (C) deadlock-api stratifikace. Kdy se liší, co která předpokládá. | tabulka v `notes/metoda.md` |
| 1.3 | Reverse-check coachless: z tabulky předmětů ověřit `WPA ≈ WR − PreBuy` (hotovo – sedí na ±0,05 pp kvůli zaokrouhlení). | ✔ |
| 1.4 | Prostudovat kalibraci: ECE (rov. 2), reliability diagramy, Kim et al. 2020 (data-uncertainty loss), Guo 2017 (temperature scaling). | checklist kalibrace |
| 1.5 | Sepsat omezení: korelace předmětů v buildu, 100% pick rate → WPA = 0, malé vzorky, komponenty vs. finální předmět. | sekce „rizika“ |

**Rozhodnutí na konci fáze 1:** primární metrika = varianta B (jednoduchá, robustní, srovnatelná s coachless), plus A jako sekundární a C jako benchmark.

---

## Fáze 2 – Data Deadlocku (2–4 dny)

| # | Úkol |
|---|---|
| 2.1 | Napojit se na data lake (DuckDB → parquet) a stáhnout vzorek: 1 patch, `game_mode='Normal'`, `match_mode in ('Ranked','Unranked')`, `match_outcome='TeamWin'`. Start: ~50k zápasů, cíl: 300k+. |
| 2.2 | Explorace: frekvence `stats.time_stamp_s` (jak husté jsou snímky?), délka zápasů, distribuce badge, chybějící hodnoty. |
| 2.3 | **Rekonstrukce stavu hry v čase t** pro oba týmy: net worth (součet, lead), K/D/A, levely, zničené objektivy do t, mid boss, počet mrtvých hráčů v t (z `death_details`), čas. Interpolace mezi snímky `stats`. |
| 2.4 | **Tabulka nákupů**: řádek = (match, hráč, item_id, tier, t_nákupu, t_prodeje/upgradu, hero, lane, badge, won). Řešit: `upgrade_id`, prodané předměty, refundy (krátký `sold_time_s − game_time_s`), flags. |
| 2.5 | Rozdělit train / calibration / test **po zápasech** (žádný únik informací mezi sadami). |

---

## Fáze 3 – Model pravděpodobnosti výhry `w(x)` (3–5 dní)

| # | Úkol |
|---|---|
| 3.1 | Feature set (analogie Tabulky 5 z Jalovaary, převedeno na Deadlock): čas; per‑tým rozdíly net worth / kills / deaths / level; počet zničených Tier1/Tier2/Barracks/Shield Gen/Titan; mid boss (kdo, kdy, jestli aktivní buff); počet mrtvých + zbývající respawn; průměrný badge obou týmů. **Bez předmětů.** Volitelně: síla hrdinů (pre-game WR hrdiny na patchi), skill hráčů (`player_rank_*`). |
| 3.2 | Sampling jako v práci: v každém 5min intervalu jeden náhodný snímek na zápas (aby pozdní fáze a husté události nepřevážily). |
| 3.3 | Baseline: logistická regrese → pak LightGBM / malá MLP. |
| 3.4 | **Kalibrace**: isotonic nebo temperature scaling na calibration setu. Cíl ECE < 1 % (Jalovaara měl 0,90 %), reliability diagram po časových pásmech 0–10/10–20/20–30/30+ min. |
| 3.5 | Symetrie: `w(x') = 1 − w(x)` – trénovat z pohledu obou týmů (augmentace zrcadlením). |
| 3.6 | Sanity: přesnost v čase (graf jako Obr. 5), důležitost features. |

---

## Fáze 4 – Výpočet WPA pro předměty (2–3 dny)

Pro každý nákup `d`:
- `pre_wp = w(x)` ve stavu těsně **před** dokončením nákupu,
- `won ∈ {0,1}`,
- (A) volitelně `post_wp = w(z)` při prodeji/upgradu/konci.

Agregace podle filtru (patch, rank, hero, tier, slot/pořadí nákupu, časové okno):

```
purchases  = n
win_rate   = mean(won)
pre_buy_wp = mean(pre_wp)
WPA (B)    = win_rate − pre_buy_wp
WPA (A)    = mean(post_wp − pre_wp)
SE         ≈ sqrt( var(won − pre_wp) / n )    # interval spolehlivosti
```

Doplňky:
- Práh `n ≥ 1000` (pod tím šedě / „low sample“).
- Shrinkage hero×item k průměru předmětu (empirický Bayes), jako deadlock-api.
- Situační rozpad: proti převážně bullet vs. spirit damage nepřátelům (analogie `X_phys`/`X_magic` z Tab. 8–9) a podle pre_wp košů (ahead / even / behind).
- Synergie: WPA podmíněná vlastnictvím jiného předmětu.

---

## Fáze 5 – Validace (2 dny)

| # | Kontrola |
|---|---|
| 5.1 | Porovnat naše WPA s `/v1/analytics/item-wpa-stats` (stejný časový rozsah a rank) – korelace pořadí (Spearman), největší rozdíly vysvětlit. |
| 5.2 | Placebo test: „náhodný falešný předmět“ přiřazený nákupům musí mít WPA ≈ 0. |
| 5.3 | Stabilita: bootstrap přes zápasy, split podle dnů – mění se pořadí? |
| 5.4 | Odborná kontrola: dávají top/bottom předměty smysl hráčům Deadlocku? (snowball předměty typu Mejai by měly mít vysoký WR, ale WPA ~ 0). |

---

## Fáze 6 – Prezentace (volitelné)

- Tabulka ve stylu coachless: Item | WPA | Buys | Pick rate | Pre-Buy WP | Win rate, filtry hero / rank / patch / tier / pořadí nákupu.
- Stránka „Co je WPA“ s vysvětlením selection bias.
- Pravidelný (denní) přepočet s časovým decayem po patchích.

---

## Technický stack (návrh)

- Python 3.11, DuckDB (data lake), Polars/Pandas, scikit-learn, LightGBM, (PyTorch pro MLP).
- Struktura: `data/` (parquet), `src/ingest.py`, `src/state.py` (rekonstrukce stavu), `src/wp_model.py`, `src/wpa.py`, `notebooks/` (EDA, kalibrace), `notes/`.

## Hlavní rizika

1. **Hustota snímků `stats`** – pokud jsou jen po minutách, stav „těsně před nákupem“ je aproximace (interpolace + události mezi snímky).
2. **Nezměřené confoundery** – kvalita hráče nad rámec badge; síla hrdiny na patchi.
3. **Rychlé patche** – nutný decay nebo filtr na patch.
4. **Korelace v buildu** – WPA předmětů se nesčítají.
5. **Licence / fair use dat** z deadlock-api (respektovat rate limity, preferovat data dumpy).

## Doporučené pořadí

Fáze 2.1–2.2 (rychlá explorace dat) **před** dokončením fáze 1. Hustota snímků rozhodne, jak přesně jde stav před nákupem zrekonstruovat. Od toho se odvíjí, jestli má smysl varianta A.
