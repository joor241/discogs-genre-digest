# labeldb: de labels achter de knop "Personal"

De knop **Personal** op de dagpagina's van de digest laat alleen platen zien
van labels waar jij al iets mee hebt, of van labels die daar dicht bij liggen.
Elke plaat die erdoor komt krijgt bovenaan een paar tags met de reden:

| tag | betekent |
|---|---|
| `Spotify 12` | 12 nummers van dit label in je Spotify-houseplaylists |
| `SoundCloud 3` | 3 likes op SoundCloud |
| `♥ 1` | 1 plaat van dit label die je in de digest een hartje gaf |
| `Sublabel of X` / `Parent of X` | volgens Discogs familie van jouw label X |
| `3 artists shared with X` | 3 artiesten brachten uit op dit label én op jouw label X |

In het paneel achter **Filter** kies je bij *Personal* tussen **My labels**
(alleen je eigen labels) en **+ related** (ook familie en verwante labels).
Personal combineert met prijs, jaar en genres. Wijs de tags aan (of tik erop)
voor de hele uitleg: uit welke playlists of likes het label komt, welke
artiesten het deelt met jouw label, hoe groot het label is, en hoeveel mensen
de plaat hebben en zoeken op Discogs.

**Gems** (naast Personal) houdt alleen de *hidden gems* over: platen die weinig
mensen hebben en zoeken op Discogs (standaard hoogstens 100 haves en 100 wants),
op een klein label (hoogstens 100 releases). De drie getallen stel je in het
paneel in. Winkels buiten Discogs geven geen haves en wants: die platen tellen
mee zolang *Also records without Discogs counts* aan staat. Een label waarvan
de lijst de grootte niet kent, telt als klein. Zo'n plaat krijgt de gouden tag
`◆ gem`. Gems werkt ook zonder Personal, dan op alle platen van de dag.

## Waar de lijst vandaan komt

Alles hier draait op je eigen pc. Wat je luistert en liket blijft in
`labeldb/data/` en `labeldb/spotify-playlists.txt`. Beide staan in
`.gitignore`, want de repo is openbaar. Alleen de samenvatting
`docs/labels.json` gaat online: labelnamen met tellingen. De pagina's hebben die
nodig.

- **Spotify**: de nummers in je playlists, met het label van elk album.
  Alleen houseplaylists tellen mee. Welke dat zijn, wordt bepaald op
  *inhoud*: per nummer kijkt de build in Discogs welke stijlen het label en de
  artiest uitbrengen. Een playlist die voor minstens de helft uit house bestaat,
  telt mee. Playlistnamen zeggen te weinig ("J 3", "Ya 3").
- **SoundCloud**: je likes. Het label wordt per like zo gevonden, het eerste
  dat lukt telt:
  1. het SoundCloud-account van de uploader staat als link bij een label op
     Discogs;
  2. de release finder koppelde de like aan een Discogs-release;
  3. het labelveld of de ℗-regel van het nummer.
- **Hartjes** in de digest (`docs/likes.json`) met een Discogs-release.
- **Verwante labels** komen uit de maandelijkse Discogs-export
  ([data.discogs.com](https://data.discogs.com/), vrij te gebruiken). Een label
  telt als verwant als:
  - minstens 2 artiesten zowel daar als op jouw labels uitbrachten,
  - en het zelf vooral house/disco uitbrengt.

  Daarnaast komen er tot 2500 **kleine labels** in (hoogstens 50 releases,
  minstens de helft house/disco): daar zitten de onbekende platen. Voor zo'n
  klein label is 1 gedeelde artiest genoeg, als die artiest niet op meer dan 30
  labels staat. Ze worden gerangschikt op het deel van hun artiesten dat ook op
  jouw labels uitbracht: 1 van de 3 wint van 2 van de 40.

  Parent- en sublabels van je labels komen er ook in, ook als ze maar een of
  twee releases hebben (dan wel vooral house/disco).

**Namen koppelen** gaat op de pagina zo, om naamgenoten te vermijden:

- Bij een plaat van Discogs is de labelnaam exact. Die moet dan precies het
  label uit de lijst zijn ("Release Records" is niet "Release Records (15)"),
  of een naam die jouw eigen bronnen eraan gaven.
- Andere winkels geven alleen een naam. Je eigen labels tellen dan gewoon mee;
  een familie- of verwant label met een naam die meerdere Discogs-labels
  dragen, niet.
- Blijft er na het weglaten van woorden als "Records", "Label" of "UK" maar één
  woord over ("Black Label Recs" wordt "black"), dan moeten de hele namen
  gelijk zijn.

Ruis valt eruit: DistroKid ("Records DK"), "Not On Label", self-releases,
distributeurs, en labels die gewoon de artiestennaam zijn.

## Bijwerken

Spotify moet open zijn via playbar (de debug-poort 9223). De build pakt dan
zelf je sessie; er wordt niets van opgeslagen.

```powershell
cd C:\Users\joork\discogs-genre-digest
python -m labeldb.spotify playlists
python -m labeldb.spotify tracks
python -m labeldb.soundcloud
python -m labeldb.build --report
```

Daarna `docs/labels.json` committen en pushen. Alle dagpagina's lezen het
bestand bij het openen, dus ook oude pagina's gebruiken meteen de nieuwe lijst.

**Playlists zelf kiezen:** open `labeldb/spotify-playlists.txt`. Zet een `x`
tussen de haken of haal hem weg, en draai `python -m labeldb.build` opnieuw. Een
keuze die je zelf maakte, blijft bij een volgende build staan. Achter elke
playlist staat waarom hij wel of niet meetelt, bijvoorbeeld
`-- 82% house (van 78 nrs)`.

**Nieuwe Discogs-export** (verschijnt elke maand, maar is alleen nodig voor
nieuwe labels en artiesten): download van data.discogs.com de bestanden
`discogs_<datum>_labels.xml.gz` (±90 MB) en `discogs_<datum>_releases.xml.gz`
(±11 GB) naar `C:\Users\joork\discogs-data`. Draai daarna:

```powershell
python -m labeldb.discogs_dump --date <datum>
```

Dat duurt ongeveer tien minuten en schrijft kleine opzoekbestanden naar
`discogs-data\derived`. De grote downloads mag je daarna weggooien.

## Bestanden

| bestand | wat |
|---|---|
| `spotify.py` | playlists en nummers via de Spotify-app (CDP op poort 9223) |
| `soundcloud.py` | likes via de SoundCloud-API, plus de koppelingen van de release finder |
| `discogs_dump.py` | Discogs-export → opzoekbestanden |
| `build.py` | alles samen → `docs/labels.json`, plus het vinkje per playlist |
| `common.py` | paden en de labelsleutel. `nameKey()` in `FILTER_JS` (`discogs_genre_digest.py`) moet precies hetzelfde doen: "Quirk Records", "Quirk (2)" en "quirk" worden alle drie `quirk` |
