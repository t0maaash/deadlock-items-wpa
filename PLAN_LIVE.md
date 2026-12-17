# Plán: živý poradce předmětů během zápasu

Cíl: během hry mít na druhém monitoru nebo na telefonu panel, který podle aktuálního stavu zápasu ukáže:

1. **Co koupit dál.** Tři předměty s odhadem přínosu v pb výhry a jednou větou proč.
2. **Kdo je hrozba.** Nepřítel s největším leadem (podíl net worth, KDA, poškození za posledních několik minut).
3. **Proti čemu itemizovat.** Převaha bullet / spirit poškození u nepřátel, léčení (anti-heal), crowd control (anti-CC), přežití.
4. **Proč.** U každého doporučení, který rys zápasu ho vyvolal (např. „nepřátelé mají 64 % spirit poškození“).

## 1. Odkud vzít živá data

### Co jsem ověřil (15. 12. 2026)

- deadlock-api umí **živý přenos libovolného zápasu**.
  - `GET /v1/matches/{match_id}/live/url` začne zápas sledovat jako divák a vrátí URL přenosu (Valve spectator broadcast).
  - `GET /v1/matches/demo/live/query?match_id=…&query=<SQL>` rovnou streamuje řádky přes Server-Sent Events, zatímco se hraje.
- Schéma přenosu (`/v1/matches/demo/schema`) má v tabulce `CCitadelPlayerController` pro každého hráče:
  - účet: `m_unEconAccountID`, tým: `m_iTeamNum`
  - hrdina: `m_PlayerDataGlobal__m_nHeroID`
  - net worth: `__m_iGoldNetWorth`, aktuální souly: `__m_iGold`
  - skóre: `__m_iPlayerKills`, `__m_iDeaths`, `__m_iPlayerAssists`, `__m_iLevel`
  - výkon: `__m_iHeroDamage`, `__m_iHeroHealing`, `__m_iSelfHealing`
  - **předměty**: `__m_vecUpgrades`
  - životy: `__m_iHealth`, `__m_iHealthMax`

  To je všechno, co poradce potřebuje.
- Limity: sledování zápasu bez API klíče 6× za hodinu z jedné IP, s klíčem 50× za hodinu. Na jeden zápas stačí jedno sledování a pak se jen čte stream, takže limity nevadí.
- Je to veřejný divácký přenos, stejný jaký používají weby kolem deadlock-api. **Nic se nečte z paměti hry a nic se do hry nevkládá**, takže se netýká anticheatu. Poradce je samostatné okno nebo webová stránka.

### Co je potřeba vyřešit: jak zjistit match_id vlastního zápasu

| Způsob | Stav |
|---|---|
| `GET /v1/matches/active?account_id=<SteamID3>` | Funguje hned, ale jen pro **top 200 zápasů** ze záložky Watch (teď jich vrací 150). Pro běžné zápasy nestačí. |
| `GET /v1/matches/live/urls` | Seznam přenosů, které už někdo spustil. Vlastní zápas v něm být nemusí. |
| Konzole hry: spouštěcí volba `-condebug` → `game/citadel/console.log` | Ověřit, jestli se do logu vypisuje match id nebo lobby id. Pokud ano, je to nejlepší cesta (plně automatické, jen čtení souboru). |
| Ruční zadání | Záchranná varianta: match id ze scoreboardu nebo z historie zápasů, případně ruční zadání hrdinů a předmětů bez přenosu. |

**Zpoždění přenosu** (spectator delay) se musí změřit. Pro rozhodování o nákupu nevadí ani zpoždění 1–2 minuty, protože se net worth a předměty mění pomalu.

## 2. Model doporučení

### Výchozí stav

Pro každý nákup už máme:

- pre-buy WP z cross-fit modelu,
- reziduum `r = výhra − p_pre`. Průměr reziduí je dnešní WPA předmětu.

Kontextový poradce potřebuje **WPA podmíněné stavem zápasu**: `E[r | předmět, kontext]`.

### Kontext (rysy)

- **Vlastní hrdina, spojenci a nepřátelé.** Vektory `hc_*`, které už model WP má.
- **Čas a stav.** Minuta, rozdíl net worth týmů, vlastní podíl net worth.
- **Hrozby.**
  - Nejbohatší nepřítel: jeho hrdina a podíl na net worth týmu. Spočítá se z `stats.net_worth` v data lake (časová řada po hráčích).
  - Nejnebezpečnější nepřítel: podíl na `stats.player_damage` za posledních ~5 minut.
- **Typ poškození nepřátel.** Odhad z jejich nakoupených předmětů: podíl útraty za weapon / spirit / vitality. Data lake rozdělení poškození podle typu nemá, ale útrata za předměty je dobrý zástupný ukazatel.
- **Léčení a CC nepřátel.** Skóre z tagů hrdinů a jejich předmětů (viz níže).
- **Co už mám.** Obsazené sloty a vlastněné předměty, kvůli komponentám a upgradům.

### Tagy předmětů a hrdinů

- **Předměty: automaticky** z `/v1/assets/items` (`properties`, `item_slot_type`, `upgrades`). Kategorie: bullet resist, spirit resist, anti-heal, odstranění debuffu nebo imunita na CC, mobilita, burst, sustain. Ručně opravit jen tam, kde vlastnosti nestačí.
- **Hrdinové: ruční tabulka** (~40 řádků). U každého hrdiny: hlavní typ poškození, míra CC (stun, slow, silence, pull), míra léčení. Používá se jen jako rys pro model a pro vysvětlení. O doporučení rozhodují data.

### Model

1. **Heterogenní efekt.**
   - Jeden gradient boosting predikuje `r` z kombinace (předmět + kontext), včetně interakcí předmět × kontext.
   - Protože je `r` už očištěné o stav hry modelem WP, jde v podstatě o R-learner (efekt předmětu podmíněný kontextem).
   - Trénovat cross-fittingem po zápasech stejně jako dnešní WPA.
2. **Shrinkage** ke globálnímu WPA předmětu podle počtu podobných nákupů. Vzácné kombinace se tak nepřestřelí.
3. **Kandidáti.** Jen předměty, které jdou reálně koupit:
   - volný slot (nebo prodej nejslabšího),
   - tier odpovídající soulům a minutě,
   - předmět ještě nevlastním,
   - upgrade z vlastněné komponenty je zvýhodněný o cenu komponenty.
4. **Pořadí.** Podle predikovaného přínosu. Pro levné předměty volitelně i podle přínosu na 1000 soulů.
5. **Matice protipředmětů** (vedlejší výstup, slouží zároveň jako kontrola). WPA(předmět | nepřítel hraje hrdinu H) − WPA(předmět), se shrinkage. Odpovídá na otázku „co se vyplácí proti Hazeovi“.

### Hlavní riziko: selection bias

Hráči kupují anti-heal **protože** nepřítel léčí. Model WP ale ví jen stav hry, ne důvod nákupu. Kontextový efekt proto může být zkreslený. Kontroluje se placebo testy (viz validace, body 2 a 3) a porovnáním se známými směry.

## 3. Jak ověřit, že to funguje

Model musí každou z kontrol níže projít, než se mu dá věřit.

1. **Backtest na odložených zápasech.**
   - Trénink na starších zápasech, test na novějších (časový řez uvnitř patche) a cross-fitting po zápasech.
   - Pro každý skutečný nákup v testu se spočítá, na kolikátém místě ho poradce měl.
   - **Hlavní metrika:** nákupy, které byly v top 3 doporučení, mají vyšší reziduum `r` než ostatní nákupy ve stejném stratu (hrdina × 5 min × WP koš). Výsledek se uvádí v pb s cluster SE po zápasech.
2. **Poradce musí porazit jednodušší varianty.** Stejná metrika jako v bodě 1 pro:
   - (a) náhodný výběr z dostupných předmětů,
   - (b) nejčastější nákup hrdiny v daném čase,
   - (c) globální WPA bez kontextu (dnešní stránka),
   - (d) WPA po hrdinech.

   Pokud kontextový model neporazí (c) a (d), kontext nepřidává nic a poradce bude jen ukazovat (d).
3. **Placebo kontextu.** Zamíchat kontext mezi zápasy ve stejném stratu (např. složení nepřátel). Přínos kontextu musí zmizet. Pokud nezmizí, model se učí šum nebo zkreslení výběru. Stejný princip jako dnešní placebo testy.
4. **Kontrola směrů (sanity).** Tabulka očekávaných směrů:
   - anti-heal má vyšší WPA proti hrdinům s léčením,
   - spirit resist proti spirit hrdinům,
   - bullet resist proti weapon buildům,
   - Debuff Remover / Unstoppable proti CC hrdinům.

   Každý řádek s odhadem a SE. Opačný směr = prošetřit, ne schovat.
5. **Kalibrace.** Predikovaný přínos (pb) proti skutečnému průměrnému reziduu v 10 koších. Musí ležet na diagonále stejně jako kalibrace modelu WP.
6. **Kontrola živých dat.**
   - Po skončení zápasu porovnat poslední stav z přenosu s finálními daty zápasu z API: hrdinové, předměty, net worth a K/D/A musí sedět.
   - Změřit zpoždění přenosu a jak často spojení vypadne.
   - Automatický test na několika zápasech ze `/v1/matches/active`. Na ty jde testovat i bez vlastního hraní.
7. **Ověření ve hře.**
   - Poradce si loguje doporučení, co jste skutečně koupil a výsledek zápasu.
   - Po ~50 hrách: shoda s doporučením a výsledky. Statisticky slabé, slouží hlavně k odhalení nesmyslů a k ladění UI.
   - Volitelně srovnání s populárními buildy (`/v1/builds`, `/v1/analytics/hero-build-stats`). Nejsou to pravdy, jen detektor podivností.

## 4. Fáze

| Fáze | Obsah | Výsledek / rozhodnutí |
|---|---|---|
| **0. Ověření živých dat** (1–2 večery) | <ul><li>Najít match_id vlastního zápasu (`-condebug`, active).</li><li>Pustit live SQL na `CCitadelPlayerController`.</li><li>Převést `m_vecUpgrades` na id předmětů.</li><li>Změřit zpoždění.</li></ul> | Go/no-go: dostanu do 2 min od začátku zápasu hrdiny, net worth a předměty všech 12 hráčů? **Hotovo 15. 12.: go**, zpoždění ~2–2,5 min, předměty 101/101 ([report](reports/live_phase0_2026-12-15.md)). Hledání vlastního match_id ověřeno 16. 12. přes `-condebug` log (`match_id=…` při připojení na server). |
| **1. Kontextová data** | Rozšířit `build_states.py` o rysy hrozeb, typ poškození nepřátel a vlastněné předměty v okamžiku nákupu (z `stats.*` a `items.*`, které už stahujeme). | Tabulka nákupů s kontextem. **Hotovo 16. 12.** (`scripts/build_context.py`, samostatně místo úpravy `build_states.py`): 21,5 M nákupů napojených na rezidua, kontrola směrů spirit / bullet obrany vychází (z = 4,5 a 6,5) ([report](reports/live_phase1_2026-12-16.md)). |
| **2. Tagy** | Automatické tagy předmětů z assets API a ruční tabulka hrdinů. | `data/tags/*.csv` v gitu. **Hotovo 16. 12.** Tagy předmětů i hrdinů automaticky (hrdinové z dat a vlastností schopností, ruční tabulka by u novějších hrdinů byla odhad). Odolnosti mají správný směr. Anti-heal a anti-CC proti složení nepřátel signál neukazují, ve fázi 3 se přidá kontext z předmětů nepřátel ([report](reports/live_phase2_2026-12-16.md)). |
| **3. Model + validace** | Kontextový model, matice protipředmětů, kontroly 1–5. | Report jako u dosavadních fází. Go/no-go: poráží WPA po hrdinech? **Hotovo 17. 12.: podmíněné go.** V top-3 backtestu kontext WPA po hrdinech neporáží (+0,06 pb, z = 0,4). Relativní predikce ale přidávají signál nad hrdiny (z = 5,9) i nad placebem (z = 3,3). Protipředměty podle nepřátelského hrdiny: nic průkazného. Poradce bude řadit podle WPA po hrdinech + korekce z kontextu ([report](reports/live_phase3_2026-12-17.md)). |
| **4. Živý klient** | Lokální Python služba: najde zápas → stream → rysy → doporučení. Jednoduchá webová stránka (otevřít na telefonu přes Wi-Fi nebo na druhém monitoru), obnovení po ~10 s. | Funkční poradce. **Hotovo 17. 12.** `scripts/live_advisor.py`: najde zápas v console.log, čte přenos a ukazuje stránku na :8765. Rysy shodné s tréninkem (37/37), v demu na živých zápasech funguje. Pořadí = 0,48 × WPA po hrdinech + 1,05 × kontext, v backtestu +1,06 pb ([report](reports/live_phase4_2026-12-17.md)). |
| **5. Provoz** | <ul><li>Napojit přetrénování na denní automatický přepočet (nový patch = nový model).</li><li>Logování her.</li><li>Kontroly 6–7.</li></ul> | Poradce se sám aktualizuje po patchích. |

## 5. Otevřené otázky

- Na čem to chcete mít? Druhý monitor / telefon (jednodušší) nebo překryvné okno přes hru (always-on-top, funguje jen v borderless režimu).
- Váš Steam účet (SteamID3) pro hledání vlastního zápasu. Zadá se jen lokálně do konfigurace, nikam se neposílá kromě dotazu na deadlock-api.
- API klíč deadlock-api (patron): není nutný, zvedne limity sledování.
