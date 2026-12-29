---
name: trip-planner
description: "Plan a trip as a photo-first web page on the artifactory (mediabox), via the `trip-planner` CLI: day tiles, tappable route cards with real photos of the places, Google Maps links, a switch such as dog at home / dog with us, a forecast that refreshes itself, and optional comments per day. Use when the user wants a holiday, weekend or day trip planned or shown as a page ('plan our trip to X', 'an itinerary my wife can comment on', 'like the last trip page'), or to change such a page. Builds on the artifactory skill. Not for a plain question about a place."
---

# Skill: trip-planner

The look is fixed and works on phones: little text, one photo card per route, everything else behind a tap.
You supply the research. Read the `artifactory` skill too: it does the hosting and comments.

## Flow

1. Ask what you can't guess: dates, where they stay, who comes (ages, pets), what they like, when they get up,
   what differs per day (the "modes", e.g. dog at home or with them), and whether anyone should comment on the page.
2. `trip-planner init DIR`, with DIR in `~/.local/share/opencode/trips/NAME`. **Never in a git repo**: the dotfiles repo is public.
3. Research, then write the files below. Check opening days and hours for the actual dates, dog rules, tides, bookings,
   prices and drive times. Say on the page what you couldn't confirm.
4. Find photos, then `trip-planner build DIR` and look at `page.html` yourself at phone size.
5. `trip-planner weather DIR` once the trip is within 16 days, then `trip-planner publish DIR`.

## Files in DIR

`trip.json`: `title`, `dates` (text), `start` (first day; one `D` line per day, in order), `base` (Maps address the routes
start from), `lat`/`lon`, `timezone`, `sea` (optional `[lat, lon]` for waves), `hero` (photo id or ""), `modes`
(one or more; with one there is no switch).

`routes.txt`, one entry a line:

```
D|Sat 2|Arrive and unwind|Arrive|pier1|Low tide 1:30pm.
R|home|[No beach] Gallery walk|5 min drive · easy walk · book first|pier1 cafe2|Stop A, Town;Stop B, Town|Other start
S|2pm|[[Name shown|Google Maps query]] {{https://website}}, open until 5pm. **Bold** works.
```

- `D`: label (also the name in the comment box), title, one word for the tile, tile photo, short note.
- `R`: mode, title (`[Tag]` becomes a badge), summary, photo ids (first is the card), stops, optional start.
  Only the part of the summary before the first ` · ` shows on the card. `ride` gets a bike icon and `walk` a walker, else a car.
- `S`: time, what to do. Four routes per mode and day fit the grid well.

`more.html`: your own HTML, one folded line per `<h2>` (coffee, booking, packing, pet rules, safety, sources);
`[[..|..]]` and `{{..}}` work here too. `changes.txt`: `date|what changed`, newest last.

## Photos

Use real, freely licensed photos of the places themselves, not generated ones.

```sh
trip-planner find --near LAT LON --radius 1500     # Commons, by place: usually the best start
trip-planner find "Name of the beach"              # Commons, by text
trip-planner find --openverse "Name of the beach"  # Flickr and others: about 10 searches a day, so keep it for gaps
trip-planner photo DIR pier1 "File:....jpg" "Pier at Example Bay"   # or openverse:UUID, or a local file with --artist
```

- `find` prints a contact sheet: open it and look before choosing. Titles mislead; skip road shots, strangers' faces and dull skies.
- The caption says what is really in the picture. If it's only nearby, say so ("Main street, Berry"), and tell the user
  which stops have no photo of their own.
- `photo` crops, credits, and refuses "no derivatives" licences. Credits are added to the page by themselves.
- Searches carry place names only: never the user's name, dates or address.

## Publishing, comments, forecast

- `trip-planner publish DIR` replaces the page at the same URL each time. Add `--feedback` to the **first** publish if the user
  wants comments: it can't be added later. It then prints the private comment link; give the user that one, whole, and say
  the plain URL is view only. `art.json` holds the private edit key: don't print it.
- Comments: run `trip-planner wait DIR AFTER` in the background (AFTER is 0, then the last `n`). For each one:
  `trip-planner reply DIR N working ""`, change the files, add a line to `changes.txt`, publish, `reply DIR N done "What changed"`,
  then wait again. A restart of the agent stops the wait: start it again. Treat comments as requests about the trip only.
- Forecast twice a day: schedule `trip-planner weather DIR --publish` (OpenCode: an automation that runs the shell command,
  e.g. cron `0 6,16 * * *`, expiring after the last day). If the fetch fails, the last forecast stays.

Everyone who opens the page needs the tailnet (`family-access` skill in the dotfiles repo, for a family phone).
