---
name: langrepack
description: Work the langrepack queue on mediabox (adds Russian/English audio from a donor release to Belarusian films, in sync) via the `langrepack` CLI - status, enqueue, priority (what goes next), exempt, override (merge outside 09:00-20:00), search, and what each job state means. Use whenever an agent on mediabox needs to look at or change the langrepack queue, instead of editing job JSON in repack/jobs/ or running the timer's unit.
---

# langrepack (mediabox)

The queue is one JSON file per library file in `/srv/media/Transmission/repack/jobs/`. A timer runs
`langrepack tick` every 15 min as user `langrepack`: it picks and fetches donors, merges ready jobs
(09:00-20:00 only, one per tick), swaps the result into the library via arr-tools, and cleans up.

- **Change the queue only through the CLI.** Every writer takes the flock on `jobs/.lock`; never edit,
  move or delete job JSON by hand (the timer would overwrite or lose it). Job files are read-only to you.
- **Exit 75** = the queue is busy (the timer is in a tick: usually seconds; a donor search or a library swap can take a minute or two). A merge runs without the queue lock (job state `merging`, which no command changes); priority, investigating, ask and alt work during it.
  Wait and retry; don't break the lock.
- You run as eugene, which owns `jobs/`, so the CLI works without sudo. Only eugene, langrepack and langrepack-web can write there.
- Never run `langrepack work` or `tick` yourself during quiet hours (~21:00 to morning): they use CPU.
  `step` is cheap (searches and adds torrents only).

## Commands

```sh
langrepack status                 # one line per job: state, id, donor torrent + progress, last note
langrepack status --json          # everything (history, donor, priority, ...); pipe through jq
langrepack enqueue "/srv/media/Media/Movies/X (2001)/x.mkv" [--title T --year Y --alt 'Русское'] [--lang bel] # films only: an SxxEyy file is refused (enqueue-series)
langrepack enqueue-series "/srv/media/Media/TV Shows/Kids/X (2012)" [--lang bel [--force-lang]]   # one job per episode; episodes wait in need_rus for season donors (slice 5c)
langrepack map "X" 1 --torrent N | --files list.txt   # dry run: which season-pack file serves which episode
langrepack recheck-bel            # search baravik now for every rus_only film and season (langrepack-recheck.timer: Sundays 10:00; hits -> bel_found)
langrepack alt <id> "English Title"   # extra search title (baravik lists English titles; Russian-named jobs need one)
langrepack priority <id|prefix>   # put it next: above every other job
langrepack priority <id|prefix> N # explicit priority (higher first); 0 clears it
langrepack exempt <id> "why"      # exceptions list: never searched or merged (e.g. no Russian dub exists)
langrepack unexempt <id> ["why"]  # off the exceptions list: back to its state before exempt
langrepack nudge <id>             # donor_download: the next tick stops+starts+reannounces the donor torrent
langrepack choose <id> <file> [--tracks 0,1 --langs rus,eng --ref 1 --base-ref 1] [--torrent N]  # a job in review: pick the donor file (and its tracks / sync track) by hand (-> ready)
                                  # --base-ref: the base track to sync on; --torrent: FILE is in another repack torrent
                                  # (it becomes the job's donor; the old torrent stays, e.g. a season pack other episodes use)
langrepack track-langs <id> bel,eng  # the library file's untagged audio by position (re-reads its audio); e.g. an untagged eng track that --lang bel made bel
langrepack samples <id>               # review "none clearly the dub": the next tick cuts a 60 s clip of each Russian dub candidate at a minute with speech (out/<id>/samples/N.mp3, j["candidates"]); listen, then `choose`. Jobs going to that review get them on their own
langrepack bel-donor <id> <file>  # a job without bel: use an `anibel fetch` file (bel dub + original audio for the sync) as donor (-> ready); staging copy kept
                                  # an `anibel fetch --subs` file: only its bel subtitles are added (synced on its audio), then the
                                  # job goes back to its state (rus_only keeps waiting for a dub). Any merge keeps the donor's bel
                                  # subtitles when the base has none (a baravik base keeps the library file's)
langrepack drop-season <Show.Sxx> <why>  # a wrong season pack (other show, sequel): torrent removed, its episodes in review or ready search again
langrepack season-donor <Show.Sxx> --torrent N "why"  # a season pack by hand (already in Transmission under repack/): the next tick maps and selects its files; one pack may serve several seasons
langrepack requeue <id> need_rus|ready|retag "why"  # a job in review, after a fix: next donor (this one's torrent
                                  # is removed) / merge again (donor files on disk) / retag (jobs with no donor)
                                  # need_rus --untry "TEXT": forget tried donors whose title holds TEXT (never really tested)
                                  # --loose (ready, or need_rus for the next donor): the user accepts a loose sync: >=4 windows, <=45 ms
                                  # need_rus also works on a donor_download or ready job (drops the donor; anibel: staging kept)
                                  # and re-reads the library file's audio (it may have been swapped)
                                  # ready --force-offset S [--stretch X]: the user's own offset, no sync verdict or verify bar (user asked only)
                                  #   --split T:B: the donor jumps at base time T to offset B (e.g. a disc join); verify must pass
langrepack remerge <id> "why" [--base /srv/media/Transmission/repack/.replaced/...]  # a done job again from its original (kept a week), e.g. after a sync fix; needs the donor on disk
langrepack remerge <id> "why" --hold     # to review with the original as base instead: then `choose` a donor file (e.g. --torrent N, --base-ref, --ref); if the verdict fails, `requeue ready --force-offset A --split T:B`
langrepack forget <id> "why"           # a job whose library file is gone for good (split, renamed episode) -> jobs/retired/ with its history; then enqueue-series adds the new files (already bel+rus: retag -> done, no CPU). Refused while a donor/merge/swap is in flight
langrepack investigating <id> --terminal tN ["what"] | --request ["what"] | --clear ["outcome"]  # card mark; --request: the web button
langrepack ask <id> "question" [--option A]... | --answer "text" | --clear  # a question on the card (needs an investigation);
                                  # the page answers, eugene's path unit types the answer into the agent's tab
langrepack-investigate <id> ["note"]  # start a sandboxed opencode agent in a Herdr tab (space investigations), up to 3 at a time;
                                  # needs the full hc: from inside the sandbox use `langrepack investigating <id> --request` instead
                                  # requests from the page start by themselves (eugene path unit: --pending)
langrepack override <hours>       # the room is free: allow merges outside 09:00-20:00 for N hours; 0 cancels
langrepack search "Title" --year Y [--alt 'Русское'] [--kind base|donor]  # ranked candidates, a human picks
```

**Order.** Jobs are processed by priority (higher first, unset = 0), then by id (alphabetical). This
order decides which `need_rus` jobs get one of the 3 donor download slots and which `ready` job the next
merge takes. A prefix sets every job whose id starts with it (later: a whole series or season).

## States

| state | meaning | who moves it |
|---|---|---|
| `need_rus` | Belarusian audio only, or neither bel nor rus (e.g. English): needs a Russian donor (episodes: one season pack, `donors/<Series.S01>` in status) | timer searches and adds the best untried donor (max 3 downloading) |
| `donor_download` | donor torrent fetching its audio files | timer; stuck 2 h -> nudged; no files after 1 day or not done after 7 -> next donor |
| `ready` | donor audio here, waiting for a merge | timer, in the window (or `override`) |
| `retag` | has bel + rus already, only track order/flags to fix | timer, in the window |
| `merging` | merge running (a crash/restart resumes it) | timer |
| `verified` | merged output checked, waiting for the library swap | timer |
| `swapped` | new file is in the library; donors to remove | timer cleanup -> `done` |
| `done` | finished | - |
| `review` | no donor worked, or the merge failed sync/verify: needs a human (see the last note, repack/logs). An episode in review keeps its season pack seeding until it is resolved | you/user: `choose`, `exempt`, or ask the user |
| `exempt` | on the exceptions list, never touched | `exempt` (by the user's decision) |
| `rus_only` / `confirm_lang` | Russian, no Belarusian (waits for a baravik release) / languages untagged: not langrepack's job as is | ask the user (an untagged track that is Belarusian needs `enqueue --lang bel`; an existing job id is refused) |
| `bel_found` | the weekly baravik re-check found a Belarusian release of a rus_only film (or season: `bases/<Series.S01>` in status) | timer downloads it in full (max 3 downloads at once) |
| `base_download` | the baravik release is downloading; it becomes the new base, the library file gives the Russian track | timer; after the swap the baravik torrent seeds 90 days, then is removed |

Ask the user before exempting a job or choosing a donor file: those are their calls.
