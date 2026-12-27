# The only way from the sandbox to hc: line 1 is a terminal, the rest a report.
# Runs outside the sandbox, once per connection. $HC_LS_SEND is the hc binary.
read -r target
# Control characters, newlines included, become spaces: a report is one line.
text=$(head -c 4000 | tr '\000-\037\177' ' ')
# Only a live agent that isn't at a prompt: in a shell the text would run, and in a
# permission dialog the Enter would answer it.
ok=$(
  "$HC_LS_SEND" ls --json |
    jq --arg t "$target" '[(if type == "array" then . else .terminals end)[]
      | select(.address == $t and .state == "live" and .agent != null and .status != "blocked")] | length'
)
if [ "$ok" != 1 ]; then
  echo "refused: $target is not a live agent terminal that can take a report"
  exit 0
fi
# The prefix also keeps a leading '!' or '/' from being read as a command.
"$HC_LS_SEND" send "$target" "[report from sandboxed opencode] $text" >/dev/null && echo sent
