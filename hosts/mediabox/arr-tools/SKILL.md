---
name: arr-tools
description: Query Radarr and Transmission on mediabox without root or keys, via the `arr-tools` CLI (Radarr movie by TMDB id, Radarr queue, Transmission torrent list/progress). Use whenever an agent on mediabox needs Radarr or Transmission data, instead of sudo, curl with an API key or RPC password, transmission-remote, or reading /run/secrets, config.xml or Transmission's settings.json.
---

# arr-tools (mediabox)

`arr-tools` talks to a local daemon that holds the Radarr API key and the Transmission RPC login.
You never see or need them.
Only user `eugene` may call it. Every call is logged: `journalctl -u arr-tools`.

## Ops (read-only)

```sh
arr-tools radarr.movie --tmdb 417859   # list (0 or 1 items): id, title, year, path, hasFile,
                                       # qualityProfile(+Id), movieFile {relativePath, size, quality, languages}
arr-tools radarr.queue                 # {totalRecords, records: [id, movieId, title, status,
                                       # trackedDownloadState, statusMessages, downloadId, outputPath, ...]}
arr-tools transmission.list [--name puss]  # list: id, name, status (text), percentDone, sizeWhenDone,
                                       # leftUntilDone, rateDownload/Upload, eta, peersConnected, uploadRatio,
                                       # downloadDir, error, errorString, addedDate, doneDate
```

Transmission notes: `--name` is a case-insensitive substring. Radarr's queue `downloadId` is the
torrent hash (not shown by transmission.list; match by name). Tracker URLs are never returned,
and any URL that looks like it carries a passkey shows as `[redacted-url]`. A Transmission auth
error is not retried (the RPC locks out after ~10 failures): report it to the user, don't loop.

Output is JSON: `{"ok": true, "result": ...}` or `{"ok": false, "error": "..."}`.
Exit code 0 ok, 1 op error, 2 daemon unreachable.

## Not available (on purpose)

Deleting, editing indexers / download clients / settings, raw API calls, reading keys.
Writes (rescan, profile change, manual import, release push, Transmission add/remove), Prowlarr
and Plex come in later slices. Need another op? Propose it as a PR to hosts/mediabox/arr-tools/ for the
user's review; don't work around the daemon.

## Rules

- Don't use sudo, `/run/secrets`, `config.xml`, `transmission-remote` or curl with keys for Radarr or
  Transmission; use this CLI.
- If an error ever shows something that looks like a key or token, stop and tell the user.
