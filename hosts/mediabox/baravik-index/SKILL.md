---
name: baravik-index
description: Search the local index of baravik.org release topics on mediabox via the `baravik-index` CLI (titles in any word order or prefix, Cyrillic or Latin, info hashes per topic). Use when baravik's own search (Prowlarr's Baravik indexer, arr-tools prowlarr.search) finds nothing but baravik may still have the title, or to look up a baravik topic, instead of scraping baravik.org.
---

# baravik-index

baravik.org's forum search misses words (topic 3003 "Common Side Effects" can't be found by "Effects").
A daily timer (`baravik-index.timer`, ~04:30) crawls the media forums into
`/var/lib/baravik-index/index.sqlite`; this CLI searches it. Read-only for agents.

```
baravik-index search "common side effects"   # any word order; words match as prefixes ("eff" finds Effects)
baravik-index search "harry potter" --json   # topic, forum, lastpost, title, imdb, magnet count, url
baravik-index show 3003                      # one topic: title, imdb ids, info hashes (btih) per post
baravik-index show 3003 --body               # plus the first post's text (quality, size, cast)
baravik-index stats                          # topics, unread, named, magnets, last full walk
```

- Searched: the forum title as written, its Latin transliteration, and (once the Haiku step has named the
  topic) its English / original / Russian / Belarusian titles and other known names. `show` lists the names
  under `names` (kind movie/series, year, season); `[...]` after a search hit is the English title.
- Naming needs a Claude token in sops; without it, or when Haiku fails, the index still updates (names
  arrive on a later run). `stats` counts `named` topics.
- Forums: 8 films, 9 Belarusfilm, 11 documentaries, 21 cartoons, 26 series, 30 theatre, 31 Belarusian subs.
- The index is at most a day old; `lastpost` is forum time (Minsk).
- Grabbing: hand the topic to the usual path (Prowlarr/arr-tools); this CLI doesn't add torrents.
- Prowlarr also searches this index: indexer "Baravik index" (baravik-index-torznab.service, 127.0.0.1:9698,
  searches only, no RSS), next to the Cardigann "Baravik". One result per topic with its newest magnet;
  titles read "Name Year|S01 Quality Res Baravik", so the Baravik custom format scores them the same.
  `arr-tools prowlarr.search` with indexer "Baravik index" queries it alone.
- Don't run `baravik-index crawl` by hand: the service user owns the DB, and the site wants a gentle pace.
