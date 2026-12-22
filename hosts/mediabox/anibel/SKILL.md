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
anibel search --local rings lord      # the local index: any word order, word prefixes (same matching as the feed)
anibel show Fallout-2-season          # slug from search; case-sensitive
anibel show Bleach --episodes 1-3,5   # big series: limit the per-episode lookups
anibel show tenki-no-ko --json        # full detail for scripts
```

`--local` reads `/var/lib/anibel-index/index.sqlite`, the whole catalogue crawled hourly by `anibel-index.timer`
(`journalctl -u anibel-index`); anibel's own search ranks badly (`Frozen 2` is buried under every `... 2`).
For subs-only titles `--local` also shows `(subs: FORM)`, how the subtitles come (table `subforms`, one episode
checked per title, up to 40 titles per hourly crawl, dead/unknown again after a week): `ass` = separate files on
anibel's player and `track` = a subtitle track in the Drive file (both: `fetch --subs` can take them); `burned` = in
the picture (nothing to take); `dead` = link gone; `unknown`. Drive files are judged from their first 4 MB (an
mp4: also its moov at the end), never downloaded whole.

`show` columns: `dub`/`sub` per episode, `host`, `audio` (languages of the audio renditions), `subs`,
`duration`, `source` (the file name anibel encoded from: compare it with the library's release).

- `host hls`: anibel's player. Video is H.264 (up to 1080p); each language is a separate audio rendition,
  `bel` = the Belarusian dub, next to the original (`en`, `ja`, ...). `subs ass` = a Belarusian .ass file.
- `host drive`: a full `[anibel dub] ...mkv` on Google Drive. Usually Belarusian audio only, one untagged
  track (`bel?`), no duration until fetched; `source` shows its name and size.
- `sub` without `dub`: subtitles only, no Belarusian audio.
- `kind`: `film` or `series` (from anibel's contentType, also in `--json`; a `cartoon` with one episode is a film). One anibel slug = one season.

## Fetch (download into staging)

```sh
anibel fetch Fallout-2-season --episodes 1        # one mkv per dubbed episode (or the film)
anibel fetch vinland-saga --episodes 1-3 --audio-only   # one .mka per episode: bel audio (default), then the original; no video/subs
anibel fetch bakemono-no-ko --subs                       # subs-only titles: <name>.bel-subs.mka = bel subtitles (+fonts) + the original audio, no video;
                                                  # langrepack bel-donor adds the subtitles to a library file (synced on that audio)
anibel fetch Bleach --out test --no-wait          # --out: folder under the staging dir; --no-wait: queue and return
anibel status                                     # recent requests: state, files, last line
anibel status <id>                                # follow one until done/failed
anibel rm <folder>                                # delete a folder under staging (e.g. a test, or after import)
anibel rm .work/<name>                            # drop kept segments you won't resume
```

- Staging: `/srv/media/Transmission/repack/anibel/<slug>/` (`<slug> - 01.mkv`, film: `<slug>.<year>.WEB-DL-anibel.mkv`, so Radarr can parse it). Same
  filesystem as the library and under repack/, so arr-tools can import it by hardlink.
- `fetch` only queues a request. The work runs in `anibel-fetch.service` as user `anibel` (it parses
  untrusted media; it has network but no access to homes). Logs: `journalctl -u anibel-fetch`.
  You can read its files but not delete them: use `anibel rm`.
- Full mkv: video (best HLS variant, or the Drive file's own), `bel` audio first and default, then the
  original audio (HLS: `en`/`ja`/... tagged eng/jpn/...), then Belarusian .ass subs if any (`субцітры` =
  full; `надпісы` = signs only, marked forced). Stream copy only (no re-encode), so it's light on CPU.
- Episodes without a dub are skipped (said so in the output); subs-only titles give nothing, except with `--subs`
  (fails if a Drive file has no subtitle tracks: its subtitles are burned into the picture).
- Idempotent: a file that is already there is skipped. A failed or interrupted fetch keeps its downloaded
  segments in `.work/`; run the same `fetch` again to resume. A request stopped mid-way (a deploy restarts the
  worker; a crash, a reboot) is queued again and resumes on its own (up to 3 times, if it was stopped within
  the last hour); otherwise `status` shows `failed: interrupted`: run it again. Output is checked (first audio is bel,
  duration within 5 s of anibel's).
- It stops if the media disk has under 30 GiB free.

## Add to Plex (fetch + import via arr-tools)

```sh
arr-tools sonarr.lookup --term "Bleach"            # tvdbId; ask the user: Kids or Regular?
anibel add Bleach --root Kids --tvdb 74796 --episodes 1-4 [--season 1] [--offset 0]
anibel add <film-slug> --tmdb 12345                # film: must already be in Radarr
```

Series: if not in Sonarr yet, it is added under `--root` with no episode monitored (nothing gets grabbed
for the episodes anibel lacks). anibel episode N -> Sonarr S`<season>`E`<N+offset>` (one anibel slug is
one season: Fallout-2-season is `--season 2`). Then: fetch, import by hardlink (Sonarr names and files
it), monitor just the imported episodes, Plex scan, `langrepack enqueue-series` (the file is
Belarusian; langrepack looks for a Russian donor).

- Never replaces a library file: episodes (or a film) that already have one are skipped and listed.
  Adding bel to those is langrepack's job (`anibel fetch --audio-only` as donor), not `add`'s.
- Kids vs Regular: always the user's call, per title. Don't add media the user didn't ask for.
- Films not in Radarr: adding movies isn't an arr-tools op; ask the user.
- Rerun the same `add` to resume: fetched files are reused, imported episodes are skipped.
- The staged copy is a second hardlink: `anibel rm <slug>` afterwards frees no space, just tidies.

Exit codes: 0 ok, 1 not found / bad input, 3 anibel answered in an unexpected shape (the undocumented API
changed or the site is down). On 3, report the message to the user; don't work around it with curl.

## Indexer and download client (Prowlarr/Sonarr)

`anibel-newznab.service` serves anibel as a Newznab feed on 127.0.0.1:9697: Prowlarr indexer `anibel`
(declared in declarr.nix), pushed to Sonarr. One release per dubbed episode, e.g.
`Fallout.S02E01.1080p.WEB-DL.AAC.H.264-anibel` (season from the title: "2 season", "3rd Season", "One Punch Man 2",
"Overlord II", else from an alt title; "Part 2" is not a season; else 1;
size estimated from the stream bitrate; for a Google Drive file, resolution and codec come from its header). Searches by TVDB id use the show's title + aliases from TVmaze, so
anime under a romaji title on anibel are found (Nige Jouzu no Wakagimi = The Elusive Samurai); those releases
are named after the TVDB title. Title searches use the local index (any word order, word prefixes; anibel's live search until the first crawl).
Films: Radarr searches by title (+ year); a dubbed film whose en/be/ru/alt title
equals it gives one release, `Your.Name.2016.1080p.WEB-DL.AAC.HEVC-anibel`, named after the searched title. App profile `anibel`: RSS, automatic and interactive search. RSS (and a query without a title) lists
the newest dubbed episodes/films from the local index, dated when a crawl first saw them (the first crawl: anibel's
release date of each title's latest dub), so a monitored, missing film or episode is grabbed within the hour or so
after anibel dubs it. Custom format `Anibel` (+500 in the family profile: below Baravik +1000, above RuTracker) ranks it: monitoring a
missing episode that anibel has dubbed gets it from anibel. Profiles never upgrade, so existing files stay.

A grab goes to Sonarr's (or Radarr's) download client `anibel` (Usenet Blackhole): it writes the .nzb into
`repack/anibel/blackhole/nzb/` (Radarr: `blackhole/radarr/nzb/`), `anibel-fetch.service` fetches the episode, then moves the finished folder
into `done/` next to it in one rename; the app imports (moves) it from there. Each grab shows in `anibel status`.

- A failed grab is invisible to the app (blackhole has no failed state): it stays in its queue. Check
  `anibel status`, then remove it from the queue (`arr-tools sonarr.queue` / `radarr.queue`, `.queue.remove`) and retry.
- `anibel add` stays the way to add a series that isn't in Sonarr (films: they must be in Radarr), or to import without a search.
