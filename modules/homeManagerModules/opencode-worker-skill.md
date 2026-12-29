---
name: herdr-subagent
description: "Start a subagent as a visible opencode tab in the Herdr app, sandboxed like this session: Opus plans, Sonnet builds. Use when the user asks for a herdr subagent, a worker or agent in a new tab, a 'subagent in opusplan mode', or to delegate to a new tab. Not the built-in subagent tool, which the user can't see."
---

# herdr-subagent (sandboxed host)

`hc run` and `herdr` don't work in this sandbox. One command starts a worker:

```sh
opencode-worker /home/eugene/dotfiles/nixos <<'TASK'
## Task
<what to do, acceptance criteria, files to read, what not to touch>
TASK
```

- The folder must be a project folder under the home (not the home itself, not a hidden folder).
- The worker sees nothing of this conversation: write a complete brief. The report-back
  line is added to it for you.
- `started t9`: the tab is in your Herdr space. Tell the user its address.
- The worker starts in plan mode (Opus). The user reads the plan in its tab and switches
  to build (Sonnet) with Tab. Say so.
- Its report arrives as your next message. Do not poll or wait for it: end your turn.
- `refused: ...` or `failed: ...`: tell the user the reason. At most 4 worker terminals stay open; only
  the user can close them.
- You can't read its screen or close it. `hc send t9 "..."` types a follow-up to it,
  while its agent is running and not at a question.
