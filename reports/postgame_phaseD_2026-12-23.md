# Můj build a návrhy výměn, fáze D (23. 12. 2026)

**Závěr:** navržené předměty dopadly v pozdějších hrách lépe než ty, které měly nahradit, i lépe než náhodná výměna. Návrhy
jsou zapnuté. Důkaz je středně silný (z 2,2 a 2,6), proto jde o doporučení, ne o jistotu.

## Jak návrh vzniká

`src/builds.py`, přepočítá se po každém rozboru zápasu:

- **Build** = předměty koupené aspoň v 60 % posledních 10 her s hrdinou. Hry ze staršího patche se
  od fáze E přehodnocují aktuálními daty (kontrola 3 běžela uvnitř jednoho patche). Nedohrané hry se nepočítají.
- **Výměna** jen za předmět stejného tieru a typu, který s hrdinou kupují aspoň 3 % hráčů a není součástkou ani vylepšením
  jiného obvyklého předmětu tieru 2–4.
- Náhrada musí mít ve chvíli nákupu vyšší skóre průměrně aspoň o 1 pb, aspoň v 60 % her, a rozdíl musí být větší než 2 SE.
- Od 5 her, nejvýš 2 výměny najednou. Odmítnutá, vrácená nebo opačná výměna se nejméně 5 her nenavrhne.

## Kontrola 3: pomáhají návrhy?

`scripts/build_check.py`: 22 058 dvojic hráč × hrdina s aspoň 6 hrami. Návrhy se složily z prvních 5 her, výsledek se měřil
v pozdějších hrách stejných hráčů na 36 509 zápasech, které model neviděl. Porovnává se uvnitř stejného hrdiny, tieru, 5 minut
a šance na výhru.

| Srovnání (stejný typ předmětu) | Rozdíl | SE | z |
|---|---|---|---|
| Navržený − nahrazovaný | **+1,20 pb** | 0,53 | 2,2 |
| Navržený − náhodná výměna | **+1,59 pb** | 0,62 | 2,6 |
| Náhodná výměna − nahrazovaný | −0,39 pb | 0,42 | −0,9 |

Předpověď byla +1,63 pb. Bez omezení na stejný typ vychází +1,04 pb (z 1,9), tedy ne lépe, a build by se posouval k obranným
předmětům. Omezení proto zůstává.

**Omezení:** srovnávají se hry, kde hráč předmět sám koupil, ne náhodně přidělené nákupy. Navržených nákupů bylo jen 4 041, protože
hráči o návrzích nevěděli. Kontrola proběhla nejdřív na necelé polovině dat (+2,57, z 1,9), pravidlo se mezi tím neměnilo.

## Kontrola 4: stabilita

Po jedné další hře zůstalo 73 % návrhů, po dvou 62 %. Žádný se neobrátil, to ale skoro ani nemohl, protože hráči návrhy
nepřijímali. Proti přehazování proto platí pojistka 5 her výše. Nepřijatý návrh může po další hře zmizet.

## Co chybí oproti plánu

- **Situační předměty** („proti Hazeovi“): z několika her na hrdinu se nedají spolehlivě poznat. Během zápasu je hlídá záložka Živě.
- **Build zvolený ve hře** se nepoužívá: u Infernuse nejde stáhnout a u ostatních hrdinů jde o build jiného autora.
