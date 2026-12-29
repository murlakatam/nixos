---
name: arr-tools
description: Use Radarr, Sonarr, Transmission, Plex and Prowlarr on mediabox without root or keys, via the `arr-tools` CLI (Radarr movie by TMDB or Radarr id, queue, queue item removal, manual import, rescan, command status; Sonarr series lookup/add, episodes, queue, queue item removal, manual import with episode mapping, rescan, rename; Transmission torrent list and per-torrent files; Plex folder scan and Fix Match; rename unmanaged library files; Prowlarr search and donor torrents in Transmission/repack: add, pick files, unlimit, remove). Use whenever an agent on mediabox needs Radarr, Sonarr, Transmission, Plex or Prowlarr, instead of sudo, curl with an API key or RPC password, transmission-remote, or reading /run/secrets, config.xml or Transmission's settings.json.
---

# arr-tools (mediabox)

`arr-tools` talks to a local daemon that holds the Radarr and Sonarr API keys, the Transmission RPC login, the Plex token and the Prowlarr API key.
You never see or need them.
Only user `eugene` may call it. Every call is logged: `journalctl -u arr-tools`.

## Read ops

```sh
arr-tools radarr.movie --tmdb 417859 | --id 66  # --id = movieId from radarr.queue; list (0 or 1 items): id, title, year, path, hasFile,
                                       # qualityProfile(+Id), movieFile {relativePath, size, quality, languages}
arr-tools radarr.lookup --term "Lost in Starlight"  # TMDB via Radarr: title, originalTitle, year, tmdbId, inRadarr
arr-tools radarr.queue                 # {totalRecords, records: [id, movieId, title, status,
                                       # trackedDownloadState, statusMessages, downloadId, outputPath, ...]}
arr-tools transmission.list [--name puss]  # list: id, name, status (text), percentDone, sizeWhenDone,
                                       # leftUntilDone, rateDownload/Upload, eta, peersConnected, uploadRatio,
                                       # downloadDir, error, errorString, addedDate, doneDate
```

```sh
arr-tools radarr.command --id 1234     # status of an import/rescan: name, status, result, message, started, ended
arr-tools transmission.files --id 7    # {id, name, downloadDir, files: [index, name, length, bytesCompleted, wanted, priority]}
arr-tools radarr.manual-import.scan --folder /srv/media/Transmission/complete/<torrent dir>
                                       # what Radarr would import: path, size, quality, languages, movieId, rejections
                                       # (movieId is Radarr's guess from the name; the import sets the movie you pass)
```

## Write ops

```sh
arr-tools radarr.manual-import --movie 27 --folder <dir> --file <path from the scan> [--file ...]
arr-tools radarr.import-stuck [--dry-run]   # finished grabs stuck on "Unable to parse file" -> the movie Radarr
                                       # grabbed them for (no file yet, one video). A timer runs it 09:00-20:50
arr-tools radarr.rescan --movie 27
arr-tools radarr.delete-movie --id 27 --title "Exact Radarr Title"  # DELETES the files too; only when the user says so
arr-tools radarr.add-movie --tmdb <tmdbId> --profile "HD - 720p/1080p" --root /srv/media/Media/Movies/Kids
                                       # monitored, NO search; a wrong profile/root lists the valid ones
arr-tools radarr.search --movie 27     # Radarr searches its indexers and grabs per profile; poll radarr.command --id
arr-tools plex.scan --path "/srv/media/Media/Movies/Kids/Puss In Boots (2011)"
arr-tools radarr.queue.remove --id 123 [--id ...]   # drop stale queue items (e.g. importBlocked after a
                                       # manual import): torrent + data stay, no blocklist. One id drops
                                       # ALL items of that download (Sonarr: one per episode); see "removed"
```

- Import: only from `/srv/media/Transmission/complete` or `/repack`, only files Radarr's own scan of
  that folder lists (quality/languages come from Radarr), always copy mode = hardlink (the torrent keeps
  seeding). Files you write there yourself (e.g. mkvmerge output) may come out 0644 despite umask 002:
  `chmod 664` them so the media group can manage them. It returns a command; poll `radarr.command --id` until `status` is `completed` or `failed`.
- Rescan after you changed a movie's files yourself (e.g. a repack swap).
- Plex scan: only under `/srv/media/Media` (Radarr's paths; mapped to Plex's own paths for you). Partial
  scan of that one folder.

```sh
arr-tools plex.matches --file "/srv/media/Media/Movies/Kids/<file>.mkv" --title tmdb-1895 [--year 2005]
                                       # current Plex match + candidates [guid, name, year, score]; --title is a
                                       # name or tmdb-<id> / imdb-tt<id>
arr-tools plex.match --file "<same>" --title tmdb-1895 [--year 2005] --guid "plex://movie/..."
                                       # Fix Match: only a guid that same search returns
```

- Use it when Plex mismatches a file it can't parse (e.g. Belarusian titles) and renaming isn't wanted.

## Donor torrents (langrepack: audio from another release)

```sh
arr-tools prowlarr.search --query "Puss in Boots 2011" [--indexer RuTracker] [--category 2000]
                                       # [handle, protocol, title, size, seeders, leechers, files, indexer, categories, publishDate]
                                       # usenet results (anibel) have handle null: listed only, not for transmission.add
arr-tools transmission.add --release <handle>   # into /srv/media/Transmission/repack, started at 1 KB/s
arr-tools transmission.files --id N             # poll until files appear (metadata), then:
arr-tools transmission.select --id N --wanted 2,3 --unwanted 0,1
arr-tools transmission.unlimit --id N           # now download the wanted files at full speed
arr-tools transmission.nudge --id N             # stuck (e.g. 99% for hours): stop, start, reannounce
arr-tools transmission.remove --id N            # when done and seeded: torrent AND its data
arr-tools transmission.retire --id N [--dry-run] # library keeps its videos: RuTracker at once, baravik after 90 days
```

Seeding rule (user, 2026-12-09, 2026-12-25): baravik grabs seed 90 days after finishing; RuTracker
torrents don't seed: `retire` them once imported, unless a langrepack job still uses them. Anything with
Belarusian audio or subtitles stays, whatever its source: the tool can't see tracks, so check with ffprobe first.

- `retire` on a RuTracker torrent (by history, else by tracker host) works in complete/ and repack/, any age;
  every video must be hardlinked in the library. If none is, use `remove`. If only some are, `--drop-unused` deletes
  the others for good: `--dry-run` lists them (`unusedVideos`); get the user's yes first.
- `retire` on a baravik grab checks Radarr/Sonarr history (by torrent hash) for a baravik grab, and that every video file is
  the very file Radarr/Sonarr list as the library copy. The library keeps it; the torrent and its other
  files (.nfo, samples) go. A repacked film's original isn't the library copy: use `remove` for it after
  its 90 days.
- `remove` on a torrent outside repack/ also checks history: a baravik grab under 90 days is refused, and
  so is any torrent whose history can't be read.
- `remove` works on any torrent under `/srv/media/Transmission` (donors in repack/, originals in
  complete/), but refuses if any of its files has more than 1 link (still in the library) or can't be
  checked. It deletes the data.
  If Radarr still lists the download in its queue, Radarr drops or flags it on its next queue refresh.
- Handles live 24 h, in memory (a daemon restart drops them: search again). URLs and magnets are
  never shown.
- `add` returns `duplicate: true` (and changes nothing) if Transmission already has the torrent.
- select/unlimit/remove only work on torrents in `repack/`; everything else is refused.
- "Done" = `leftUntilDone == 0` in transmission.list (wanted files only), not percentDone.

Transmission notes: `--name` is a case-insensitive substring. Radarr's queue `downloadId` is the
torrent hash (not shown by transmission.list; match by name). Tracker URLs are never returned,
and any URL that looks like it carries a passkey shows as `[redacted-url]`. A Transmission auth
error is not retried (the RPC locks out after ~10 failures): report it to the user, don't loop.

## Sonarr (TV)

```sh
arr-tools sonarr.series --tvdb <tvdbId> | --title "little disasters"  # already in Sonarr: id, path, qualityProfile, episode counts
arr-tools sonarr.lookup --term "Little Disasters"   # TVDB via Sonarr: title, year, tvdbId, seasons, inSonarr
arr-tools sonarr.add-series --tvdb <tvdbId> --profile "HD - 720p/1080p" --root "/srv/media/Media/TV Shows/Regular"
                                       # monitored, season folders, NO search; a wrong profile/root lists the valid ones
                                       # --monitor none: series monitored, no episodes (nothing grabbed until you
                                       # monitor some with sonarr.episodes.monitor); default all. With none it waits
                                       # (up to 60 s) for Sonarr's first refresh; a "note" in the answer = check again
arr-tools sonarr.episodes --series 12  # id, seasonNumber, episodeNumber, title, hasFile, monitored
arr-tools sonarr.episodes.monitor --series 12 --episode S01E01 --episode S01E02E03 --monitored true|false
                                       # only those episodes; refuses any not in that series
arr-tools sonarr.episodes.search --series 12 --episode S01E05 [--episode ...]
                                       # Sonarr searches its indexers and grabs per profile; poll sonarr.command --id
                                       # Rejects season packs: when releases are whole seasons (RuTracker
                                       # "S1E1-12 of 12"), use sonarr.season.search
arr-tools sonarr.season.search --series 12 --season 1   # one whole season, season packs too; poll sonarr.command --id
arr-tools sonarr.series.monitor --series 12 --monitored true|false   # series flag only; automatic search needs it true
arr-tools sonarr.reassign --series 24 --file "<library episode file>" --episode S02E14 [--episode ...]
                                       # a mislabelled file becomes other episode(s) of the same season: imported
                                       # under the new name first, then the old record dropped; old name kept in
                                       # repack/.replaced/<date>/ for a week. Refuses: target episode has a file,
                                       # file in an active langrepack job. Plex-scanned after.
arr-tools sonarr.replace --series 24 --old "<library episode file>" \
    --part /srv/media/Transmission/repack/<dir>/part-001.mkv=S02E12 --part .../part-002.mkv=S02E13
                                       # prepared parts (e.g. a joined double episode cut with mkvmerge --split,
                                       # 664 group media, under repack/) take the old file's place, each as its
                                       # episode(s); old kept in .replaced/<date>/ for a week. Parts must cover
                                       # every episode old had; refuses an episode holding another file, or an
                                       # active langrepack job on old. Plex-scanned after.
arr-tools sonarr.remove-series --series 12 --title "Exact Sonarr Title"  # drop a wrong match from Sonarr; files stay
                                       # (then library.rename can fix the folder for Plex). Refused with queue items
arr-tools sonarr.queue
arr-tools sonarr.queue.remove --id 123 [--id ...]   # same as radarr.queue.remove
arr-tools sonarr.manual-import.scan --folder "/srv/media/Transmission/complete/tv-sonarr/<torrent dir>"
                                       # path, seriesId/seriesTitle, episodes ["S01E02"], quality, languages, rejections
arr-tools sonarr.manual-import --series 12 --folder <dir> --file "<path>=S01E01" --file "<path>=S01E02E03"
arr-tools sonarr.rescan --series 12
arr-tools sonarr.rename --series 12 [--dry-run]  # old -> new paths (Sonarr's preview); without --dry-run also renames
arr-tools sonarr.command --id 1234
```

- `--file PATH` alone uses Sonarr's own match (refused unless it matched that series); `PATH=S01E02`
  sets the episode yourself (files named "Show 1.avi" etc. that Sonarr cannot parse).
- Same rules as Radarr: only from `complete/` or `repack/`, only files in Sonarr's scan, hardlink,
  poll `sonarr.command`, then `plex.scan` the series folder if Plex did not pick it up.
- Kids or Regular root: ask the user if unsure.
- Renaming on import is on (declarr.nix `config.naming.renameEpisodes`); `sonarr.rename` fixes files
  imported before that. Sonarr tells Plex (onRename); the torrent keeps its own names (hardlinks).

Output is JSON: `{"ok": true, "result": ...}` or `{"ok": false, "error": "..."}`.
Exit code 0 ok, 1 op error, 2 daemon unreachable.

## Move between root folders (e.g. Kids <-> Regular)

```sh
arr-tools radarr.move --id 16 --root /srv/media/Media/Movies/Regular
arr-tools sonarr.move --id 7 --root "/srv/media/Media/TV Shows/Kids"
```

- `--root` must be one of Radarr's/Sonarr's own root folders (the error lists them). Refused while an active
  langrepack job works on a file in the folder. The folder keeps its
  name. Radarr/Sonarr move the files; the op waits up to 100 s, then Plex-scans the old and new folders.
  `moved: false` means it's still moving: run `plex.scan` on both later.
- Refused while the movie/series has a queue item, or if the target folder already exists. Waits for
  any running `library.swap`; a swap planned on the old path will then refuse (probe again).

## Rename files Radarr/Sonarr don't manage

```sh
arr-tools library.rename --old "/srv/media/Media/TV Shows/Kids/Мама Му і крумкач" \
  --new "/srv/media/Media/TV Shows/Kids/Mamma Moo and the Crow (2009) {tvdb-99941}"
```

- File or folder, anywhere under `/srv/media/Media` (Kids <-> Regular, TV Shows <-> Movies too). Never
  overwrites; missing parent folders are created. Plex-scans the old and new parent folders.
- Refused for anything inside a Radarr movie / Sonarr series folder (use radarr.move, sonarr.move,
  sonarr.rename) and for root folders.
- `--series N`: a loose episode file (e.g. a special sitting in Movies/) into Sonarr series N's folder, as
  `Season 04/Show - S04E44 - Title.ext`; Sonarr rescans and takes it (then `sonarr.rename` for its naming).
  Its old folder is removed if that leaves it empty.
- For Plex: TV as `Show (Year) {tvdb-N}/Season 01/Show - S01E01 - Title.ext` (Specials = `Season 00`),
  movies as `Title (Year) {tmdb-N}/<file>`; or keep the name and use plex.match (movies).

## Extras (trailers, making-of)

```sh
arr-tools library.add-extra --movie 104 --kind "Trailers" --file "/srv/media/Transmission/complete/radarr/<dir>/<file>.mkv"
```

- Copies it to `<movie folder>/<kind>/` (kinds: see --help); Plex titles the extra after the file name. Never overwrites.

## Subtitles next to a video

```sh
arr-tools library.add-subtitle --video "/srv/media/Media/Movies/Regular/<film>/<film>.mkv" --file "/srv/media/Transmission/repack/out/<dir>/<anything>.en.sdh.srt"
```

- Copies it next to the video as `<video stem>.<lang>[.sdh|.forced].<ext>`. Plex reads that as an external subtitle.
- lang, flag and ext come from the end of the file name: a 2-letter ISO 639-1 code, then optionally `.sdh` or
  `.forced`, then `.srt`, `.ass` or `.sup`. Anything else is refused.
- The copy is 664, group media. It never overwrites, and the folder is Plex-scanned afterwards.
- The name follows the video's stem. If the video is later swapped to another extension with the same stem, the name still matches.

## Library swap (repack in place)

```sh
stat -c '%i %Y' "<old>"                # probe: inode and mtime (seconds); pass them back unchanged
arr-tools library.swap --old "/srv/media/Media/Movies/Kids/<file>.mp4" \
  --new /srv/media/Transmission/repack/<file>.mkv --expect-inode 123 --expect-mtime 1765000000
# then, as needed: radarr.rescan --movie N (if Radarr manages it), plex.scan --path "<old's folder>"
```

- `new` must be a regular file under repack/ (not `.replaced/`), group media, mode 664 (`chmod 664`).
- `old` must be group media and group-writable (664) too: keeping its backup link needs that
  (fs.protected_hardlinks). Library files Radarr wrote 644 are refused, library unchanged. Check
  `stat -c '%a %G'` at probe time and report 644 files to the user; you can't chmod them.
  In the opencode sandbox group media shows as `nogroup`: that is not a fault.
- Refused if old's inode or mtime changed since your probe. The name keeps old's stem and takes new's
  extension (`.mp4` -> `.mkv`). The library name never disappears during the swap.
- Old is kept as a hardlink in `repack/.replaced/<date>/<path under Media>` for a week (user rule).
  A second swap of the same file on the same day keeps it as `<stem>.1<ext>`, then `.2`, ... (`keptAt` says which).
  Don't delete it yourself: `arr-tools library.purge-replaced [--dry-run]` removes date folders
  older than 7 days (from the folder name) and returns {purged, bytes, skipped}.
- `new` stays in repack/ as a second link to the library file; leave it.

## Not available (on purpose)

Deleting (other than dropping queue items and radarr.delete-movie on the user's word), editing indexers / download clients / settings, raw API calls, reading keys.
Profile change, release push, editing series (sonarr.remove-series only drops the entry, never files). Transmission changes outside `repack/`. Need another op? Propose it as a PR to
hosts/mediabox/arr-tools/ for the user's review; don't work around the daemon.

## Rules

- Don't use sudo, `/run/secrets`, `config.xml`, `transmission-remote` or curl with keys for Radarr,
  Transmission, Plex or Prowlarr; use this CLI.
- If an error ever shows something that looks like a key or token, stop and tell the user.
