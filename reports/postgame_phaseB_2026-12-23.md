# Rozbor po zápase, fáze B: výpočet a kontroly (23. 12. 2026)

**Závěr:** skóre rozhodnutí má na nových zápasech skutečný signál a správnou velikost. Rozbor se dá ukázat na stránce (fáze C).

## Co rozbor počítá

`src/postgame_analysis.py`, spouští se přes `scripts/analyze_match.py`:

- **Nákupy:** stav hry ve chvíli nákupu a skóre živého poradce pro všechny koupitelné předměty stejného tieru. „Ztráta“ = skóre
  nejlepšího předmětu − skóre koupeného. Slabý nákup: ztráta ≥ 2 pb a mimo top 3. Součástka, která se potom změnila ve
  vylepšení, se mezi slabé neřadí.
- **Načasování** předmětů tieru 3 a 4, **souly, smrti, farma a neutracené souly** proti hráčům stejného hrdiny
  (67 799 zápasů, `scripts/build_postgame_ref.py`).
- **Smrti a poškození** podle nepřátel a typu, a jestli proti nim byla obrana. **Šance na výhru** po minutách.

## Kontrola 1: shoda s živým poradcem

5 vlastních zápasů s logem, 149 snímků (`scripts/postgame_parity.py`):

| Co | Shoda |
|---|---|
| Předměty v ruce | 99 % snímků úplně stejné |
| Prvních 6 doporučení v tieru | 86 % společných |
| Šance na výhru | průměrný rozdíl 6 pb |

Doporučení se liší i proto, že starší logy vznikly se staršími verzemi WPA a dat top hráčů. Šance na výhru se liší, protože finální data
mají souly jen po 3–5 min a mezi nimi se dopočítávají. Poškození a počty smrtí sedí s oficiálními součty přesně (11 z 11 zápasů).

## Kontrola 2: dopadají dobré nákupy lépe?

`scripts/postgame_check.py`: 416 560 nákupů z 11 970 zápasů, na kterých se kontextový model neučil. WPA předmětů je z verze
z 16. 12. Porovnává se výsledek proti šanci před nákupem, uvnitř stejného hrdiny, tieru, 5 minut a šance na výhru.

| Srovnání | Rozdíl | SE | z |
|---|---|---|---|
| Ztráta pod 1 pb vs. od 2 pb | **+2,14 pb** | 0,33 | 6,6 |
| Top 3 vs. ostatní | +1,19 pb | 0,21 | 5,8 |
| Top 3 vs. ostatní, bez volby top hráčů | +1,05 pb | 0,21 | 5,0 |
| Skutečný rozdíl na 1 pb odhadnuté ztráty | **1,02** | 0,15 | 6,9 |

Drží to v celé hře: do 10. minuty +0,97, 10.–20. minuta +1,59, později +1,05 pb.

## Omezení

- Je to souvislost z mnoha her, ne důkaz, že by jiný nákup konkrétní zápas vyhrál.
- Skóre hodnotí každý předmět zvlášť. Nezná souhru celého buildu a u Infernuse a Vindicty dává často nahoru obranné předměty.
  Poskládat build jen z prvních míst by proto bylo špatně; fáze D musí hlídat poměr typů předmětů a mít vlastní kontrolu.
- Srovnání s ostatními hráči je přes všechny ranky, vaše zápasy v datech rank nemají.
- Po patchi je potřeba srovnávací hodnoty přepočítat (denní aktualizace to zatím nedělá, patří do fáze E).

## Vedlejší oprava živého poradce

Poradce nabízel i součástky předmětů, jejichž vylepšení už hráč má: 129 z 3 108 doporučení v logu. V datech se takový nákup
skoro nevyskytuje (1 ze 137 812). Teď je vynechává.
