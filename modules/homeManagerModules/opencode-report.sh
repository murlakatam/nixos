# The only way into hc from the sandbox, and from mediabox over the tailnet: line 1
# is a terminal, the rest a report. Runs once per connection. $HC_LS_SEND is the hc
# binary. Set for the TCP listener: $REPORT_FROM, the only peer IP accepted (systemd
# gives REMOTE_ADDR), and $REPORT_LABEL, the sending machine. Its report may start with a
# line `from=<terminal>`: only a claim, shown to the reader and never used to pick a target.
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
text=$(head -c 4000 | tr '\000-\011\013-\037\177' ' ')
from=
if [ -n "${REPORT_LABEL-}" ] && [[ $text =~ ^from=(t[0-9a-z]+)$'\n' ]]; then
  from=${BASH_REMATCH[1]}
  text=${text#*$'\n'}
fi
text=${text//$'\n'/ }
# Only a live agent that isn't at a prompt: in a shell the text would run, and in a
# permission dialog the Enter would answer it. Agents are listed by name because hc
# also reports a shell tab's `agent`, as "zsh".
# Any hc call would start a core that isn't running, with this service's
# environment: a desktop only autostarts its core with its graphical session.
if ! pgrep -u "$(id -u)" -f 'herdr-core serve' >/dev/null; then
  echo "refused: no herdr-core is running on this machine, so the report was dropped"
  exit 0
fi
ls=$("$HC_LS_SEND" ls --json)
ok=$(
  jq --arg t "$target" '[(if type == "array" then . else .terminals end)[]
      | select(.address == $t and .state == "live" and (.agent | IN("claude-code", "opencode", "codex")) and .status != "blocked")] | length' <<<"$ls"
)
if [ "$ok" != 1 ]; then
  echo "refused: $target is not a live agent terminal that can take a report"
  exit 0
fi
# The sender's tab name, if this machine's hc lists that terminal.
if [ -n "$from" ]; then
  where=$(jq -r --arg a "$REPORT_LABEL/$from" '[(if type == "array" then . else .terminals end)[]
    | select(.address == $a) | .where | strings][0] // "" | gsub("[[:cntrl:]]"; " ")' <<<"$ls")
  from=": ${where:+$where, }$from"
fi
# The prefix also keeps a leading '!' or '/' from being read as a command.
"$HC_LS_SEND" send "$target" "[report from ${REPORT_LABEL:-sandboxed opencode}$from] $text" >/dev/null && echo sent
