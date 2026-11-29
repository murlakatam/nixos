---
name: arr-tools
description: Query Radarr on mediabox without root or API keys, via the `arr-tools` CLI (movie by TMDB id, download queue). Use whenever an agent on mediabox needs Radarr data, instead of sudo, curl with an API key, or reading /run/secrets or config.xml.
---

# arr-tools (mediabox)

`arr-tools` talks to a local daemon that holds the Radarr API key. You never see or need the key.
Only user `eugene` may call it. Every call is logged: `journalctl -u arr-tools`.

## Ops (slice 1: read-only)

```sh
arr-tools radarr.movie --tmdb 417859   # list (0 or 1 items): id, title, year, path, hasFile,
                                       # qualityProfile(+Id), movieFile {relativePath, size, quality, languages}
arr-tools radarr.queue                 # {totalRecords, records: [id, movieId, title, status,
                                       # trackedDownloadState, statusMessages, downloadId, outputPath, ...]}
```

Output is JSON: `{"ok": true, "result": ...}` or `{"ok": false, "error": "..."}`.
Exit code 0 ok, 1 op error, 2 daemon unreachable.

## Not available (on purpose)

Deleting, editing indexers / download clients / settings, raw API calls, reading keys.
Writes (rescan, profile change, manual import, release push), Prowlarr, Transmission and Plex
come in later slices. Need another op? Propose it as a PR to hosts/mediabox/arr-tools/ for the
user's review; don't work around the daemon.

## Rules

- Don't use sudo, `/run/secrets`, `config.xml` or curl with keys for Radarr; use this CLI.
- If an error ever shows something that looks like a key or token, stop and tell the user.
