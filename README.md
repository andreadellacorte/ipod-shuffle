# iPod shuffle applet

A small local web page for managing a 1st/2nd generation (screenless) iPod shuffle
without iTunes: list what's on it, play songs in the browser, upload and delete songs,
and rebuild the `iTunesSD` database so every file on the iPod actually plays.

## Run

```sh
python3 app.py            # then open http://127.0.0.1:8765
python3 app.py --open     # same, and open the browser
python3 app.py --mount "/run/media/$USER/IPOD" --port 8765
```

You need Python 3.10+ (standard library only) and `ffmpeg`/`ffprobe` on PATH.
The server listens only on 127.0.0.1. It finds the iPod at `--mount`, then `$IPOD_MOUNT`,
then any `/run/media/$USER/*` with an `iPod_Control/iTunes` folder.

## What it does

- **List**: every audio file in `iPod_Control/Music/F*`, with tags read by ffprobe and cached in
  `cache/tags.json`, and a badge showing its position in `iTunesSD`, or **missing** if the iPod won't play it.
- **Rebuild database**: rewrites `iTunesSD`, `iTunesStats`, `iTunesShuffle` and `iTunesPState`
  from the files on the iPod (`shuffledb.py`, a Python 3 port of KeyJ's `rebuild_db.py` 1.0-rc1).
  Existing entries are reused. The header shows whether the current `iTunesSD` matches the
  `rebuild_db.py` layout. `iTunesDB` is left alone: these shuffles read only `iTunesSD`.
- **Upload**: use the button or drop files on the page. MP3 and AAC `.m4a` files are copied as they are;
  FLAC, OGG, Opus, WAV (and ALAC `.m4a`) are converted to 192 kbps MP3 with ffmpeg, keeping the tags.
  Files go into the emptiest `Fxx` folder under a random iTunes-style name, then the DB is rebuilt.
  An upload that doesn't fit in the free space (minus 2 MB kept free) is refused.
- **Delete**: ✕, then confirm. This removes the file and rebuilds the DB.
- **Play**: ▶ streams the file from the iPod, with seeking; ⏮/⏭ move through the list.
- **Artwork**: album covers come from the art embedded in the file, else MusicBrainz + Cover Art Archive.
  Artist photos come from MusicBrainz, then Wikidata, then Wikimedia Commons. Everything is cached in `cache/art/`.
  Lookups send a generic User-Agent, keep to MusicBrainz's 1 request/second limit, and retry when it's busy (503).
  When offline the page just shows no picture.

Only `iPod_Control/Music` and the DB files in `iPod_Control/iTunes` are ever written.
Floola, Calendars, Contacts, Notes and Lyrics are never touched.

## Backups

Before its first write, the applet copies `iTunesSD`, `iTunesDB`, `iTunesShuffle`, `iTunesStats`,
`iTunesPState` and `iTunesPrefs` into `backups/original/`, once and never again. Before every
later write it copies them into `backups/last/`. To restore, copy the files back into
`iPod_Control/iTunes/` on the iPod. `backups/` and `cache/` are gitignored.

Eject the iPod properly (`udisksctl unmount -b /dev/sdX`, or from the file manager) before unplugging it.

## Licence

GPL-3.0-or-later (see `LICENSE`). `shuffledb.py` is a port of rebuild_db.py by Martin Fiedler,
released under GPL v2 or later, and is used here under GPL v3 or later as that licence allows.
