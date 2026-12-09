---
name: anibel
description: Look up Belarusian dubs and subtitles on anibel.net (anime and films/series) from mediabox via the `anibel` CLI - search by title (en/be/ru/alt), show a title's episodes with dub/sub per episode, host (HLS or Google Drive), audio languages, subtitle files and durations. Use when the user asks "is X on anibel?", "does anibel have a Belarusian dub of X?", or before fetching something from anibel, instead of curl against anibel.net/graphql or api.anibel.stream.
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

Exit codes: 0 ok, 1 not found / bad input, 3 anibel answered in an unexpected shape (the undocumented API
changed or the site is down). On 3, report the message to the user; don't work around it with curl.
