[English](README.md) | [Slovenčina](README.sk.md) | [Čeština](README.cs.md)

# archivczsk-iptvexternal

Vlastní repozitář doplňků pro [ArchivCZSK](https://github.com/archivczsk/archivczsk)
Enigma2 plugin.

Přidává podporu externích IPTV zdrojů (Tvheadend server, M3U playlist)
generováním Enigma2 userbouquetů a injektováním EPG, takže kanály se
zobrazí nativně v seznamu kanálů Enigma2, a obsahuje také doplňky
streamovacích služeb, které nejsou v oficiálním repu (OKTAGON.tv,
Twitch, World Poker Tour, PlayLive.net).

## Doplňky v tomto repu

### 🎬 plugin.video.tvheadend — Tvheadend klient

Klient pro [Tvheadend](https://tvheadend.org/) server přes ArchivCZSK
framework:

- Procházení Tvheadend kanálů (živá TV + rádio) přímo z ArchivCZSK
- Dva režimy připojení: **HTTP API** (port 9981) nebo nativní protokol
  **HTSP** (port 9982) — volitelné v nastavení. HTSP načte všechna data
  (kanály, EPG, DVR, tagy) přes jedno spojení; streamování jde vždy přímo
  přes Tvheadend HTTP endpoint (9981)
- Přehrávání DVR archivu s vyhledáváním podle názvu a žánrovou kategorizací
- Stahování piconů přes Tvheadend `imagecache` endpoint
- Auto-generovaný Enigma2 userbouquet pro TV + Rádio
- Přímá EPG injekce do Enigma2 `eEPGCache` (bez potřeby epgimport pluginu)
- Nativní DVB přehrávač (OE≥2.5) pro zapínání v userbouquetu i přehrávání
  přímo v doplňku (živé vysílání) — přehrává přes hardwarový demux přijímače, čímž
  zachová nativní DVB titulky/teletext; vyžaduje na Tvheadend serveru povolenou
  plain/basic autentizaci (Authentication type = „Both plain and digest")
- Lokalizace: 🇸🇰 slovenština, 🇨🇿 čeština, 🇬🇧 angličtina

### 📡 plugin.video.e2m3u2bouquet — E2m3u2bouquet

Konvertuje M3U playlist do Enigma2 userbouquetu — funguje s jakýmkoliv
M3U zdrojem:

- Stažení a parsování M3U playlistu (HTTP, HTTPS, gzip)
- Generuje `userbouquet.m3u_iptv.tv` (+ `.radio` pro rozhlasové stanice)
  s tvg-id mapováním
- XMLTV EPG injekce (vlastní feed nebo TVH XMLTV endpoint)
- Stahování piconů z `tvg-logo` URL
- XML pro custom třídění a přejmenování skupin
- Volitelná Tvheadend integrace (obohacení kanálů přes TVH API)
- Auto-refresh playlistu a EPG na nastavitelné intervaly (4h, 8h, 24h, 2d, 7d)

### 🥊 plugin.video.oktagontv — OKTAGON.tv

Klient pro [OKTAGON.tv](https://oktagon.tv/) (OKTAGON MMA), který běží na
platformě Tivio / Streamonline:

- Přihlášení účtem OKTAGON.tv (3-krokový login OKTAGON → Tivio)
- Živé přenosy, turnaje (seskupené do sérií), zápasy, pořady, záznamy
  a PPV balíčky
- Přenosy, které OKTAGON v zemi diváka přesměrovává na partnerskou službu,
  jsou v seznamu označené jejím názvem; doplněk řekne, kde je přenos
  dostupný, a otevře vyhledávání v doplňku té služby (pokud je nainstalovaný)
- Vyhledávání v turnajích, pořadech, jménech bojovníků i v názvech videí
  (na straně doplňku — OKTAGON nemá veřejný vyhledávací endpoint)
- Přehrávání přes DASH/HLS proxy (streamy jsou bez DRM), YouTube promo videa
  se přehrají přes `plugin.video.yt`
- Běží na Pythonu 2 i 3 (starší image)
- Lokalizace: 🇸🇰 slovenština, 🇨🇿 čeština, 🇬🇧 angličtina

### 🎮 plugin.video.twitch — Twitch

Klient pro [twitch.tv](https://www.twitch.tv/):

- Živé streamy: všechny, slovenské a české, nebo podle kategorií
- Kanály se záznamy vysílání a klipy
- Vyhledávání kanálů, kategorií a streamů
- Oblíbené kanály uložené v doplňku
- Volitelné přihlášení kódem (twitch.tv/activate): sledované kanály z účtu a videa jen pro předplatitele kanálu
- Výběr kvality až po zdrojovou, volitelný stream jen se zvukem (streamy jsou bez DRM)
- Lokalizace: 🇸🇰 slovenština, 🇨🇿 čeština, 🇬🇧 angličtina

### ♠️ plugin.video.wpt — World Poker Tour

Klient pro [worldpokertour.tv](https://www.worldpokertour.tv/) (platforma OTTera):

- Živý kanál s právě běžícím pořadem a TV programem
- Videoarchiv ve stejných řadách jako na webu (sezóny, série, speciály),
  se stránkováním
- Vyhledávání
- Přehrávání přes HLS proxy s výběrem kvality (streamy jsou bez DRM)
- Bez přihlášení
- Lokalizace: 🇸🇰 slovenština, 🇨🇿 čeština, 🇬🇧 angličtina

### 🎟️ plugin.video.playlive — PlayLive.net

Klient pro [PlayLive.net](https://playlive.net/) — živé a VOD přenosy
pay-per-view (platforma Streamonline):

- Katalog z veřejné nabídky: právě běží, nadcházející a odvysílané eventy,
  videa / záznamy, celá nabídka a vyhledávání (na straně doplňku)
- Upoutávky se přehrají bez přihlášení (HLS s výběrem kvality)
- Placené přenosy se přehrají přes proxy ArchivCZSK (DASH)
- **Přihlášení kódem** stejně jako oficiální Smart TV aplikace: na
  `playlive.net/logcode` vygeneruješ 6místný kód a zadáš ho v doplňku —
  bez captchy a bez prohlížeče na přijímači. Přihlášení e-mailem a heslem
  není podporováno, PlayLive ho chrání reCAPTCHA Enterprise
- Vypršené přihlášení doplněk rozpozná a nabídne nové přihlášení;
  odhlášení z hlavního menu
- Do logu se nikdy nezapíše session ani přístupový token streamu
- Lokalizace: 🇸🇰 slovenština, 🇨🇿 čeština, 🇬🇧 angličtina

## Instalace v ArchivCZSK

V ArchivCZSK GUI přejdi na správu repozitářů a přidej URL tohoto repa.
Podrobný postup se doplní, jakmile bude funkce oficiálně dostupná v ArchivCZSK.

## Vývoj a vydávání nových verzí

Source code každého doplňku je ve vlastním adresáři v kořeni repa:
`plugin_video_tvheadend/`, `plugin_video_e2m3u2bouquet/`,
`plugin_video_oktagontv/`, `plugin_video_twitch/`,
`plugin_video_wpt/` a `plugin_video_playlive/`.

### Přidání nových lokalizačních stringů

Po přidání volání `_('...')` v Python kódu nebo nových labelů v
`settings.xml`:

```bash
./rebuild_lang.sh plugin_video_e2m3u2bouquet
```

Skript aktualizuje `resources/language/cs.po` a `sk.po` o nové stringy.
Otevři `.po` soubor v [POEditor](https://poeditor.com/) (nebo `poedit`)
a přelož prázdné `msgstr` záznamy.

### Vydání nové verze

Po úpravě kódu a/nebo překladů:

```bash
# Bump verzi v addon.xml + přidej záznam do changelog.txt
vim plugin_video_e2m3u2bouquet/addon.xml      # version="0.1.4"
vim plugin_video_e2m3u2bouquet/changelog.txt  # 0.1.4 - changelog entry

# Build ZIP do repo/ + auto-update addons.xml + auto-commit
./make_release.py

# Push na GitHub
git push
```

ArchivCZSK auto-update detekuje vyšší verzi v `addons.xml` na GitHubu
a nabídne update koncovým uživatelům.

### Struktura repa

```
.
├── README.md                                ← anglická verze
├── README.sk.md                             ← slovenská verze
├── README.cs.md                             ← tato stránka (česká)
├── addons.xml                               ← manifest (auto-managed by make_release.py)
├── make_release.py                          ← release script
├── rebuild_lang.sh                          ← .po regenerátor
├── addon_settings2pot.py                    ← helper pro extrakci stringů ze settings.xml
├── .gitignore
├── LICENSE                                  ← GPL-2.0 licenční text
├── repo/                                    ← release ZIPy (jeden sub-dir per addon)
│   ├── plugin.video.tvheadend/
│   │   └── plugin.video.tvheadend-<version>.zip
│   ├── plugin.video.oktagontv/
│   │   └── plugin.video.oktagontv-<version>.zip
│   ├── plugin.video.twitch/
│   │   └── plugin.video.twitch-<version>.zip
│   ├── plugin.video.wpt/
│   │   └── plugin.video.wpt-<version>.zip
│   ├── plugin.video.playlive/
│   │   └── plugin.video.playlive-<version>.zip
│   └── plugin.video.e2m3u2bouquet/
│       └── plugin.video.e2m3u2bouquet-<version>.zip
├── plugin_video_oktagontv/                  ← source: klient OKTAGON.tv
├── plugin_video_twitch/                     ← source: klient Twitch
├── plugin_video_wpt/                        ← source: klient World Poker Tour
├── plugin_video_playlive/                   ← source: klient PlayLive.net
├── plugin_video_tvheadend/                  ← source: Tvheadend klient
└── plugin_video_e2m3u2bouquet/              ← source: M3U to Bouquet
```

### Lokalizace — file layout

`.po` soubory jsou **na top-levelu** language adresáře:

```
plugin_video_e2m3u2bouquet/
└── resources/
    └── language/
        ├── cs.po       ← české překlady (commitované)
        └── sk.po       ← slovenské překlady (commitované)
```

`.mo` soubory **nejsou commitované** — `make_release.py` je vytvoří přes
`msgfmt` přímo do release ZIPu na
`resources/language/<lang>/LC_MESSAGES/<addon_id>.mo`.

## Původ

Tento repozitář obsahuje doplňky které napájejí externí IPTV zdroje
(Tvheadend server, M3U playlist) do Enigma2 přes ArchivCZSK framework
a automaticky generují userbouquety pro procházení v Enigma2 channel
listu, a také doplňky streamovacích služeb, které nejsou součástí
oficiálního repa (zatím klienti OKTAGON.tv / OKTAGON MMA,
Twitch, World Poker Tour a PlayLive.net).
Původně navrženo jako PR do oficiálního
[`archivczsk/archivczsk-doplnky`](https://github.com/archivczsk/archivczsk-doplnky)
repa — po review jsme se s autorem ArchivCZSK
([@skyjet18](https://github.com/skyjet18)) dohodli, že pluginy budou
udržovány v tomto samostatném repu, takže release cyklus si děláme
sami a uživatelé si ho přidají do ArchivCZSK GUI jen pokud chtějí.

## Licence

Pod licencí GNU General Public License v2.0 — plný text v souboru
[LICENSE](LICENSE). Stejná licence jako ArchivCZSK.
