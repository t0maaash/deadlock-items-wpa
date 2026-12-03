# Fáze 2.3 – rekonstrukce stavu hry + baseline WPA (2026-12-03)

Vzorek: 24 477 kompletních zápasů 6v6 (po hotfixu 2026-11-30), viz [eda_2026-12-03.md](eda_2026-12-03.md).

## Co se počítá (`src/state.py`)

Stav v čase t (z pohledu Team0, pak převod na „own / enemy“ libovolného týmu):

| Rys | Zdroj | Přesnost |
|---|---|---|
| net worth týmů | snímky `stats.net_worth`, lineární interpolace (+ syntetický snímek 0 v t = 0) | přibližná |
| hodnota předmětů v ruce | nákupy shop předmětů × `cost`, odečet při prodeji / spotřebě jako komponenta | přesná |
| kills týmů | `death_details` hráčů druhého týmu | přesná (viz validace) |
| počet mrtvých | smrt → respawn (`death_duration_s`, oříznuto další smrtí téhož hráče) | přesná |
| objektivy (zničené každým týmem) | `objectives.*`: Guardians (T1), Walkers (T2), Base Guardians, Shrines, Patron | přesná |
| mid boss | `mid_boss.team_claimed` – počet + sekundy od posledního | přesná |
| `since_snap_s` | jak starý je poslední snímek net worth | – |

Implementace: kumulativní součty událostí + `ASOF JOIN` v DuckDB → 4,86 M stavů nákupů + 377 k tréninkových stavů za ~45 s.

- **Stav nákupu** = stav v `t_nákupu − 1 s`, z pohledu kupujícího (`data/purchase_states.parquet`).
- **Tréninkové stavy** = v každém 5min okně zápasu 1 náhodný čas (jako Jalovaara 2024), obě perspektivy (`data/train_states.parquet`).

## Validace (`scripts/validate_states.py`)

1. **Kills na konci zápasu** (z `death_details`) vs. součet finálních kills hráčů: přesná shoda v 70,7 % zápasů, průměrná odchylka 0,48 killu (z ~80). Rozdíl jsou nejspíš smrti bez hráčského killera (neutrálové/troopeři).
2. **Počet mrtvých** v intervalu 0–6, hodnota předmětů nikdy < 0. (Původně max 9 kvůli 0,3 % překrývajících se smrtí – opraveno.)
3. **Interpolace net worth** (leave-one-out na snímcích, tj. s dvojnásobnou mezerou – horní odhad chyby):

   | minuta | 6 | 9 | 12 | 15 | 20 | 25 | 30 | 35 | 40 |
   |---|---|---|---|---|---|---|---|---|---|
   | MAE leadu (souls) | 1 423 | 2 053 | 2 741 | 3 775 | 5 560 | 7 444 | 8 630 | 8 530 | 9 369 |
   | medián \|lead\| | 1 652 | 2 871 | 4 133 | 5 594 | 8 836 | 12 788 | 18 625 | 22 709 | 21 423 |

   Interpolace je hrubá. Zkoušel jsem „hybrid“ (přesná hodnota předmětů + interpolace neutracených soulů) – vyšel **hůř** ve všech časech, proto zůstává lineární. Model dostává přesné kills / předměty / objektivy jako samostatné rysy, takže nepřesnost net worth částečně kompenzuje.
4. Podíl hodnoty předmětů na net worth roste z 0,64 (0–5 min) na ~0,89 (30+ min), nikdy > net worth → účetnictví předmětů je konzistentní.

## Baseline model WP (`scripts/baseline_wpa.py`)

HistGradientBoosting na tréninkových stavech, split 80/20 **podle zápasů**.

| | Accuracy | ECE |
|---|---|---|
| celkem (75 122 testovacích stavů) | **73,4 %** | **0,82 %** |
| 0–10 min | 60,4 % | 0,94 % |
| 10–20 min | 69,6 % | 1,20 % |
| 20–30 min | 79,0 % | 1,70 % |
| 30–40 min | 86,5 % | 1,25 % |
| 40–50 min | 86,3 % | 2,03 % |

Pro srovnání Jalovaara (LoL, 350k zápasů): 75,9 % / 0,90 %. Na 24k zápasech bez ranku a síly hrdinů je to dobrý start.

## Baseline WPA (jen nákupy z testovacích zápasů)

**Systematický bias zmizel.** Průměrné WPA přes všechny nákupy daného tieru:

| Tier | WR | Pre-buy WP | WPA |
|---|---|---|---|
| 1 | 50,04 | 49,96 | +0,08 pb |
| 2 | 50,72 | 50,30 | +0,43 pb |
| 3 | 50,59 | 50,65 | −0,05 pb |
| 4 | 55,28 | 55,59 | −0,31 pb |

Hrubý náhled ze zastaralého snímku dával u tier 4 +1 až +6 pb u téměř všech předmětů. Teď je tier 4 kolem nuly a pořadí se výrazně mění, např.:

- **Silencer**: WR 57,3 % (jeden z nejvyšších) → WPA −1,6 pb (kupuje se, když tým vede).
- **Frenzy**: WR 60,1 % → WPA −1,1 pb.
- **Lightning Scroll** +4,1, **Indomitable** +2,6, **Infuser** +2,0, **Escalating Exposure** +1,5 pb.
- Nejhorší tier 4: **Cursed Relic** −3,4, **Echo Shard** −3,0, **Colossus** −2,8 pb.

Kompletní tabulka: [baseline_wpa_items.csv](baseline_wpa_items.csv) (tier 1–4, n ≥ 1000).

⚠ **Zatím nebrat jako výsledek**: hodnotí se jen 20 % nákupů (testovací zápasy), směrodatné chyby jsou 0,4–1,5 pb, takže většina rozdílů není statisticky významná; model nemá rank ani sílu hrdinů.

## Další kroky

1. **Cross-fitting** (5-fold out-of-fold predikce) → WPA ze všech nákupů, ne jen z 20 %.
2. Víc dat: celé období od patche 26. 11. (stovky tisíc zápasů).
3. Rysy modelu: rank (`badge_own/enemy`, jen ranked), síla hrdinů v draftu (pre-game WR hrdinů), interakce s časem.
4. Kalibrace (isotonic) a reliability diagramy; cílit ECE < 1 % i v pozdní hře.
5. WPA po hrdinech + shrinkage k průměru předmětu; srovnání s `/v1/analytics/item-wpa-stats`; placebo test.
