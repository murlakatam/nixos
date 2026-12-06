---
name: arr-tools
description: Use Radarr, Transmission and Plex on mediabox without root or keys, via the `arr-tools` CLI (Radarr movie by TMDB id, queue, manual import, rescan, command status; Transmission torrent list and per-torrent files; Plex folder scan). Use whenever an agent on mediabox needs Radarr, Transmission or Plex, instead of sudo, curl with an API key or RPC password, transmission-remote, or reading /run/secrets, config.xml or Transmission's settings.json.
---

# arr-tools (mediabox)

`arr-tools` talks to a local daemon that holds the Radarr API key, the Transmission RPC login and the Plex token.
You never see or need them.
Only user `eugene` may call it. Every call is logged: `journalctl -u arr-tools`.

## Read ops

```sh
arr-tools radarr.movie --tmdb 417859   # list (0 or 1 items): id, title, year, path, hasFile,
                                       # qualityProfile(+Id), movieFile {relativePath, size, quality, languages}
arr-tools radarr.queue                 # {totalRecords, records: [id, movieId, title, status,
                                       # trackedDownloadState, statusMessages, downloadId, outputPath, ...]}
arr-tools transmission.list [--name puss]  # list: id, name, status (text), percentDone, sizeWhenDone,
                                       # leftUntilDone, rateDownload/Upload, eta, peersConnected, uploadRatio,
                                       # downloadDir, error, errorString, addedDate, doneDate
```

```sh
arr-tools radarr.command --id 1234     # status of an import/rescan: name, status, result, message, started, ended
arr-tools transmission.files --id 7    # {id, name, downloadDir, files: [index, name, length, bytesCompleted, wanted, priority]}
arr-tools radarr.manual-import.scan --folder /srv/media/Transmission/complete/<torrent dir> [--movie 27]
                                       # what Radarr would import: path, size, quality, languages, movieId, rejections
```

## Write ops

```sh
arr-tools radarr.manual-import --movie 27 --folder <dir> --file <path from the scan> [--file ...]
arr-tools radarr.rescan --movie 27
arr-tools plex.scan --path "/srv/media/Media/Movies/Kids/Puss In Boots (2011)"
```

- Import: only from `/srv/media/Transmission/complete` or `/repack`, only files Radarr's own scan of
  that folder lists (quality/languages come from Radarr), always copy mode = hardlink (the torrent keeps
  seeding). It returns a command; poll `radarr.command --id` until `status` is `completed` or `failed`.
- Rescan after you changed a movie's files yourself (e.g. a repack swap).
- Plex scan: only under `/srv/media/Media` (Radarr's paths; mapped to Plex's own paths for you). Partial
  scan of that one folder.

Transmission notes: `--name` is a case-insensitive substring. Radarr's queue `downloadId` is the
torrent hash (not shown by transmission.list; match by name). Tracker URLs are never returned,
and any URL that looks like it carries a passkey shows as `[redacted-url]`. A Transmission auth
error is not retried (the RPC locks out after ~10 failures): report it to the user, don't loop.

Output is JSON: `{"ok": true, "result": ...}` or `{"ok": false, "error": "..."}`.
Exit code 0 ok, 1 op error, 2 daemon unreachable.

## Not available (on purpose)

Deleting, editing indexers / download clients / settings, raw API calls, reading keys.
Profile change, release push, Transmission add/remove and Prowlarr come in later slices. Need another op? Propose it as a PR to hosts/mediabox/arr-tools/ for the
user's review; don't work around the daemon.

## Rules

- Don't use sudo, `/run/secrets`, `config.xml`, `transmission-remote` or curl with keys for Radarr,
  Transmission or Plex; use this CLI.
- If an error ever shows something that looks like a key or token, stop and tell the user.
