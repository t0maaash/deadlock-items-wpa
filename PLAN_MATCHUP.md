# Plán: rady podle soupeře na lince a v týmu, osobní build s cenou

Stav: **hotovo 23. 12. 2026**, výsledky v [reports/matchup_2026-12-23.md](reports/matchup_2026-12-23.md).

## Cíl

1. Seznam doporučených předmětů počítá s tím, **proti komu stojíte na lince** a **koho má soupeř v týmu**.
2. Pro každou sestavu soupeřů vznikne **build s nejvyšší očekávanou šancí na výhru za souly, které budete mít**, s ohledem na vaši
   zkušenost.

## Co data unesou (změřeno předem na 270 tisících zápasů)

| Otázka | Výsledek | Důsledek |
|---|---|---|
| Je linka známá živě? | Ano, `m_nOriginalLaneAssignment` v přenosu, 1 / 4 / 6, na lince 2 na 2 | Soupeři na lince jsou známí od začátku hry |
| Mění soupeř hodnotu předmětu? | Ano, směrodatná odchylka 0,16 pb na nepřítele, shoda dvou nezávislých půlek 0,32 | Použít, smrštěné podle šumu |
| Je vliv soupeře na lince jiný? | Ano, zvlášť do 20. minuty, ale je zašuměný (shoda 0,07–0,08) | Zvláštní, silně smrštěný člen jen do 20. minuty |
| Opakují se výsledky hráče proti konkrétnímu hrdinovi? | **Ne** (0,00001 ± 0,00009) | Z vlastních výher proti hrdinovi se build učit nesmí, jen se ukážou |
| Má hráč předměty, které mu sedí? | Slabě: starší hry předpovídají novější až od 3 her s předmětem (1,45 ± 0,42) | Osobní oprava s vahou n / (n + ~1000) her |

## Postup

1. **Vliv soupeřů** (`scripts/build_matchups.py`): předmět × nepřítel v týmu a předmět × soupeř na lince, po odečtení obecné síly
   předmětu i nepřítele, smrštěno k nule. Váhy ve skóre z regrese na druhé polovině zápasů, společně s WPA hrdiny a volbou top hráčů,
   aby se nic nepočítalo dvakrát.
2. **Osobní zkušenost:** vlastní hry z logu a z veřejných dat (`scripts/own_history.py`, filtr běží jen na tomto počítači).
   Síla zvyku (hraje se s předmětem lépe, když ho hráč už kupoval?) se nepotvrdila, v modelu není.
3. **Build s cenou** (`src/build_planner.py`): vybírá pořadí nákupů s nejvyšším součtem očekávaného přínosu. Omezení: souly podle času
   (vaše obvyklé tempo), počet míst, vylepšení ze součástek, obvyklý poměr typů u hrdiny a jen předměty, které s hrdinou lidé kupují.
4. **Stránka:** Živě – soupeři na lince a důvody, build na tento zápas s cenou a průběžnou útratou. Můj build – plánovač, kde se
   vybere hrdina a soupeři i mimo hru, a vaše bilance proti hrdinům.
5. **Denní aktualizace** vše obnoví po patchi.

## Kontroly (naučit na jedné půlce zápasů, měřit na druhé)

1. Vliv soupeře v týmu a na lince má na druhé půlce kladný sklon aspoň o 2 SE. Linka prošla na soulech, na výhře ne (0,34 ± 0,24):
   ve skóre má jen tuto malou váhu, protože vliv na souly je jistý.
2. Hráči, jejichž nákupy jsou blíž plánu, vyhrávají za stejné souly víc, než čekala jejich situace.
3. Osobní člen se použije jen s vahou, kterou má na datech jiných hráčů.
4. Poradce živě a plánovač berou vliv soupeřů ze stejného místa, build nikdy nepřekročí rozpočet ani počet míst.
