# Plán: rozbor po zápase a úpravy vlastních buildů

Stav: všechny fáze (A–E) hotové 23. 12. 2026. Oproti plánu fáze D nemá situační předměty a build se skládá vždy z vašich
nákupů, ne z buildu ve hře ([proč](reports/postgame_phaseD_2026-12-23.md)).

**Cíl:** po dohrání zápasu se na stránce poradce objeví rozbor nákupů. Z něj a z předchozích her poradce navrhne úpravy
vašeho buildu pro daného hrdinu. Změna platí, až ji potvrdíte.

## 1. Co je ověřené (23. 12.)

| Otázka | Zjištění |
|---|---|
| Jsou data po zápase dostupné? | Ano, `/v1/matches/{id}/metadata`. U vašich 4 zápasů z 18.–21. 12. vše: nákupy a prodeje s časem, smrti, zdroje soulů, poškození po hráčích. Pátý (159550246, 23. 12.) vrátil 404: „Failed to fetch match salts“. |
| Musí při zápase běžet poradce? | Ne. Stačí číslo zápasu. Rozbor tak půjde i pro hry, kde poradce selhal. |
| Pozná se, který build jste měl zapnutý? | Částečně. Data obsahují první build zvolený na začátku hry: ve 3 ze 4 zápasů je, v jednom chybí. Obsah se podařilo stáhnout u 1 ze 3 (Grey Talon, cizí veřejný build, 10 kategorií). U Infernuse je jen id 7 bez obsahu. |
| Dá se build ve hře přepsat programem? | Bezpečně zatím ne. Hra je drží v binárním `cached_hero_builds.kv3` (KV3 verze 5), který synchronizuje Steam Cloud; vyzkoušená knihovna `keyvalues3` ho neumí ani přečíst. API umí buildy jen číst. |

**Důsledek:** „váš build“ bude uložený u poradce a zobrazený na jeho stránce. Do hry změnu přenesete ručně, rozbor vypíše
přesně co odebrat, co přidat a kam. Do souborů hry poradce nezapisuje.

## 2. Hlavní zásada: jeden zápas build nemění

Výhra nebo prohra jednoho zápasu o předmětu neříká skoro nic, rozhoduje 12 hráčů a náhoda. Kdyby se build měnil podle
výsledku, honil by šum. Proto:

- **Jak dobrý předmět je**, určují modely ze statisíců zápasů (WPA po hrdinech + kontext + top hráči, tedy dnešní skóre).
- **Vaše zápasy** určují, co z buildu opravdu kupujete, kdy, proti komu hrajete a kde se od lepší volby *opakovaně* odchylujete.
- Rozbor jednoho zápasu je zpětná vazba. Návrh změny buildu vzniká až z více her se stejným hrdinou.

## 3. Rozbor zápasu

1. **Nákupy.** Pro každý nákup se složí stav hry v tu chvíli a spočítá se, jak by ho poradce seřadil mezi dostupnými předměty
   stejného tieru: pořadí, rozdíl proti nejlepší volbě v pb a důvod. Ukážou se 3 nejlepší a 3 nejslabší rozhodnutí.
2. **Načasování.** Kdy jste měl klíčové předměty proti obvyklému času u stejného hrdiny, a dlouho neutracené souly.
3. **Průběh.** Křivka šance na výhru s vyznačenými nákupy a smrtmi.
4. **Kdo vás zabíjel.** Poškození od jednotlivých nepřátel a jestli jste proti nim měl obranu.
5. **Mimo itemy.** Souly za minutu, smrti a farma proti hráčům stejného hrdiny. Kvůli tomu, aby se prohra způsobená
   něčím jiným nesváděla na build.

Rozdíl v pb je odhad z průměru mnoha her, ne důkaz, že jiný nákup by zápas vyhrál. Stránka to tak musí psát.

## 4. Úpravy buildu

- **Výchozí build:** ten, který jste měl ve hře zvolený. Když chybí, složí se z vašich nejčastějších nákupů a potvrdíte ho.
- **Struktura:** základ (kupovat vždy) podle fáze hry + situační předměty s podmínkou („proti Hazeovi“, „hodně spirit poškození“).
- **Návrh výměny** vznikne, jen když platí vše:
  - aspoň 5 her s hrdinou na aktuálním patchi,
  - náhrada vychází lépe ve většině z nich a průměrný rozdíl je větší než jeho nejistota,
  - je ve stejném tieru a fázi hry a nerozbije cestu přes komponenty.
- Předmět výhodný jen proti některým nepřátelům jde do situačních, základ se nemění.
- **Nejvýš 2 změny najednou**, každá s důvodem a tlačítky Přijmout / Odmítnout. Odmítnutý návrh se nevrací, dokud se nezmění data.
- **Historie verzí** s možností vrátit se. Po novém patchi se build přepočítá hned, bez čekání na 5 her.
- Živý poradce pak u doporučení označí, co je z vašeho buildu.

Hranice (5 her, 2 změny) prošly kontrolou 3. Navíc se vyměňuje jen v rámci stejného typu (weapon / spirit / vitality).

## 5. Jak to poběží

1. Číslo zápasu si poradce uloží při připojení (řádek v `console.log`, funguje už dnes).
2. Po konci zkouší stáhnout data v prodlužujících se intervalech. Co se nestihne, dokončí při dalším zapnutí. Spouštěč
   navázaný na Steam totiž končí 15 s po hře.
3. Na stránce přibudou záložky **Poslední zápas** a **Můj build**.

Soukromí: na API jde jen číslo zápasu a id buildu, nikdy číslo účtu. Rozbory a buildy zůstávají lokálně v `data/` mimo git.

## 6. Kontroly

1. **Shoda s živým poradcem:** na zápasech s logem musí rozbor z finálních dat dát ve stejném čase podobné pořadí.
2. **Skóre rozhodnutí má smysl:** na odložených zápasech mají nákupy označené jako dobré vyšší reziduum WPA než označené jako slabé.
3. **Úpravy buildu pomáhají:** u hráčů s mnoha hrami za stejného hrdinu se návrh složí ze starších her. V novějších hrách musí
   mít navržené předměty vyšší reziduum než ty nahrazené, a to víc než náhodná výměna ve stejném tieru.
   **Když to nevyjde, automatické návrhy se nezapnou** a zůstane jen rozbor.
4. **Stabilita:** přidání jednoho zápasu nesmí build překlápět tam a zpět.

Z vašich vlastních her účinek průkazně ověřit nepůjde, bude jich málo.

## 7. Fáze

| Fáze | Obsah | Hotovo, když |
|---|---|---|
| **A. Data** | Seznam vlastních zápasů, stahování s opakováním, změřit za jak dlouho po hře jsou data a jak často chybí. | Nový zápas se stáhne sám. Go/no-go: data chodí dost rychle a spolehlivě. **Hotovo 23. 12.: go** (výsledky níže). |
| **B. Rozbor** | Výpočet z části 3, kontroly 1 a 2, zpětně vaše 4 zápasy. | Rozbor vašich posledních her sedí s tím, co si z nich pamatujete. **Spočítáno 23. 12.**, obě kontroly prošly, posouzení hráčem zbývá ([report](reports/postgame_phaseB_2026-12-23.md)). |
| **C. Stránka** | Záložka Poslední zápas. | Po hře se rozbor objeví bez příkazu. **Hotovo 23. 12.** Spouštěč po stažení dat sám pustí `scripts/analyze_match.py`; v testu na skutečném zápase byl rozbor hotový 7 s po spuštění stahování a stránka ho sama otevřela. Během hry zůstávají vepředu živé rady. Kvůli spouštěči přes Steam, který končí 15 s po hře, se ukládá i `data/postgame/rozbor.html` s posledními 30 zápasy. |
| **D. Build** | Výchozí build, návrhy výměn, kontroly 3 a 4, záložka Můj build, verze. | Kontrola 3 vyšla a návrhy jdou přijmout i vrátit. |
| **E. Propojení** | Označení buildu v živém poradci, přepočet po patchi v denní aktualizaci. | Živé doporučení a build si neodporují bez vysvětlení. **Hotovo 23. 12.** (výsledky níže). |

### Výsledek fáze E (23. 12.)

- **Živě:** předměty z buildu mají štítek „v buildu“ a sekce „Další z vašeho buildu“ ukazuje nejbližší 4. Když mimo build vychází
  něco aspoň o 1 pb líp, je u toho co, o kolik a proč. „Zvažte výměnu“ jen u stejného typu, jiný typ je poznámka.
  Na 151 snímcích z vlastních her nebyl žádný rozpor bez vysvětlení; „zvažte výměnu“ mělo 175 ze 493 položek.
- **Po patchi:** `update_pipeline.py` po přepočtu WPA obnoví srovnávací data a pustí `analyze_match.py --rescore` (dohromady asi
  minuta). Hry ze staršího patche si nechají původní rozbor, přepočítá se jen hodnocení pro build. Na návrhy se tak nečeká na nové
  hry a dřívější odmítnutí přestanou platit. Vyzkoušeno na kopii dat se simulovaným patchem.
- **Omezení:** nová WPA mají po patchi několik dnů zpoždění (data lake). 
- **Nové předměty a modely** (`scripts/refresh_models.py`, volá denní aktualizace): po patchi nebo při změně předmětů znovu složí
  tabulku předmětů a hrdinů a naučí kontextový model i šanci na výhru. Poradci je předá, jen když projdou kontrolou na zápasech,
  na kterých se neučily; jinak zůstanou předchozí. Pokusy se zapisují do `reports/model_refresh.csv`.
  - Předmět se zařadí až od 500 nákupů v normální hře. API teď vrací 69 vánočních předmětů, které si nikdo nekoupil.
  - Zkouška 23. 12. bez předání: 13 minut, 33 402 zápasů k učení, 12 382 ke kontrole. Signál nového modelu 1,11 ± 0,19 (1 = přesný),
    proti současnému −0,17 ± 0,16 pb, tedy srovnatelné. Současný model je ze stejného patche, proto zůstal.
  - Zbývá ruční: předmět s úplně novým druhem vlastnosti nedostane tag (výpis „bez tagu“ v logu) a váhy skóre 0,48 a 1,05 se neladí.

### Výsledek fáze A (23. 12.)

`scripts/postgame.py`, na pozadí ho pouští spouštěč `advisor_service.py`. Testy: `scripts/test_postgame.py`.

- **Pokrytí:** staženo 11 z 12 zápasů nalezených v logu hry a v logech poradce (18.–23. 12.). Chybí 158385914
  (21. 12. 19:58, další zápas začal o pár minut později), takže se nejspíš vůbec nerozehrál. Zkouší se dál 14 dní.
- **Rychlost:** změřená zatím na jednom zápase (159550246): konec 18:43:19, v 18:46:30 data ještě nebyla, v 18:47:32 ano,
  tedy 3–4 min. Těsně předtím šel dotaz, při kterém si API zápas vyžádá od Steamu, a mohl to urychlit. Rozsah se od teď
  ukládá u každého zápasu.
- **Obsah:** všech 11 má 12 hráčů, nákupy, smrti a poškození po hráčích. Průběžné statistiky jsou po 3–5 min,
  takže souly v okamžiku nákupu bude nutné dopočítat mezi vzorky.
- **Zvolený build:** známý u 9 z 11 zápasů.
- **Hrdinové:** Infernus 6 her, Vindicta 4, Grey Talon 1.

Zápis přímo do hry není součástí plánu. Vrátit se k němu má smysl, jen pokud se objeví oficiální cesta.

## 8. Rizika

- Data některých zápasů z API nepřijdou. Stránka to musí napsat, ne mlčet.
- Hrdinové, které hrajete málo, 5 her na patch nenasbírají. Zůstane u nich rozbor a obecný doporučený build.
- Street Brawl se vynechá, modely ho neumějí.
