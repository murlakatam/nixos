# The only way into hc from the sandbox, and from mediabox over the tailnet: line 1
# is a terminal, the rest a report. Runs once per connection. $HC_LS_SEND is the hc
# binary. Set for the TCP listener: $REPORT_FROM, the only peer IP accepted (systemd
# gives REMOTE_ADDR), and $REPORT_LABEL.
if [ -n "${REPORT_FROM-}" ] && [ "${REMOTE_ADDR-}" != "$REPORT_FROM" ]; then
  echo "refused: reports are not accepted from this address"
  exit 0
fi
read -r target
# Over the tailnet, only this machine's own terminals, never ones it links to.
if [ -n "${REPORT_FROM-}" ] && [[ $target == */* ]]; then
  echo "refused: $target is not a terminal on this machine"
  exit 0
fi
# Control characters, newlines included, become spaces: a report is one line.
text=$(head -c 4000 | tr '\000-\037\177' ' ')
# Only a live agent that isn't at a prompt: in a shell the text would run, and in a
# permission dialog the Enter would answer it. Agents are listed by name because hc
# also reports a shell tab's `agent`, as "zsh".
ok=$(
  "$HC_LS_SEND" ls --json |
    jq --arg t "$target" '[(if type == "array" then . else .terminals end)[]
      | select(.address == $t and .state == "live" and (.agent | IN("claude-code", "opencode", "codex")) and .status != "blocked")] | length'
)
if [ "$ok" != 1 ]; then
  echo "refused: $target is not a live agent terminal that can take a report"
  exit 0
fi
# The prefix also keeps a leading '!' or '/' from being read as a command.
"$HC_LS_SEND" send "$target" "[report from ${REPORT_LABEL:-sandboxed opencode}] $text" >/dev/null && echo sent
