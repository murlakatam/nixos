---
name: anibel
description: Look up and download Belarusian dubs and subtitles from anibel.net (anime and films/series) on mediabox via the `anibel` CLI - search by title (en/be/ru/alt), show a title's episodes with dub/sub per episode, host (HLS or Google Drive), audio languages, subtitle files and durations; fetch dubbed episodes/films as mkv (bel + original audio + bel subs) or bel-only .mka into a staging dir. Use when the user asks "is X on anibel?", "does anibel have a Belarusian dub of X?", or wants something downloaded from anibel, instead of curl/ffmpeg against anibel.net, api.anibel.stream or Google Drive.
---

# anibel (mediabox)

anibel.net hosts Belarusian dubs (`dub`) and subtitles (`sub`) of anime and cinema (films and series).
No torrents, no login. `anibel` uses the same public endpoints as anibel's own player.

```sh
anibel search fallout                 # anime + cinema only (manga/games dropped); matches en, be, ru and alt titles
anibel search "attack on titan" --json
anibel show Fallout-2-season          # slug from search; case-sensitive
anibel show Bleach --episodes 1-3,5   # big series: limit the per-episode lookups
anibel show tenki-no-ko --json        # full detail for scripts
```

`show` columns: `dub`/`sub` per episode, `host`, `audio` (languages of the audio renditions), `subs`,
`duration`, `source` (the file name anibel encoded from: compare it with the library's release).

- `host hls`: anibel's player. Video is H.264 (up to 1080p); each language is a separate audio rendition,
  `bel` = the Belarusian dub, next to the original (`en`, `ja`, ...). `subs ass` = a Belarusian .ass file.
- `host drive`: a full `[anibel dub] ...mkv` on Google Drive. Usually Belarusian audio only, one untagged
  track (`bel?`), no duration until fetched; `source` shows its name and size.
- `sub` without `dub`: subtitles only, no Belarusian audio.
- `kind`: `film` or `series` (from anibel's contentType, also in `--json`). One anibel slug = one season.

## Fetch (download into staging)

```sh
anibel fetch Fallout-2-season --episodes 1        # one mkv per dubbed episode (or the film)
anibel fetch vinland-saga --episodes 1-3 --audio-only   # one .mka per episode: only the bel track
anibel fetch Bleach --out test --no-wait          # --out: folder under the staging dir; --no-wait: queue and return
anibel status                                     # recent requests: state, files, last line
anibel status <id>                                # follow one until done/failed
anibel rm <folder>                                # delete a folder under staging (e.g. a test, or after import)
```

- Staging: `/srv/media/Transmission/repack/anibel/<slug>/` (`<slug> - 01.mkv`, film: `<slug>.mkv`). Same
  filesystem as the library and under repack/, so arr-tools can import it by hardlink.
- `fetch` only queues a request. The work runs in `anibel-fetch.service` as user `anibel` (it parses
  untrusted media; it has network but no access to homes). Logs: `journalctl -u anibel-fetch`.
  You can read its files but not delete them: use `anibel rm`.
- Full mkv: video (best HLS variant, or the Drive file's own), `bel` audio first and default, then the
  original audio (HLS: `en`/`ja`/... tagged eng/jpn/...), then Belarusian .ass subs if any (`субцітры` =
  full; `надпісы` = signs only, marked forced). Stream copy only (no re-encode), so it's light on CPU.
- Episodes without a dub are skipped (said so in the output); subs-only titles give nothing.
- Idempotent: a file that is already there is skipped. A failed or interrupted fetch keeps its downloaded
  segments in `.work/`; run the same `fetch` again to resume. Output is checked (first audio is bel,
  duration within 5 s of anibel's).
- It stops if the media disk has under 30 GiB free.

Exit codes: 0 ok, 1 not found / bad input, 3 anibel answered in an unexpected shape (the undocumented API
changed or the site is down). On 3, report the message to the user; don't work around it with curl.
