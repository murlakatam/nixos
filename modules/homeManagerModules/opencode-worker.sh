# Starts one sandboxed opencode worker in a new herdr-core terminal, for a sandboxed
# caller that is untrusted. Runs once per connection, outside the sandbox. Input: the
# folder, the caller's terminal (only a claim, used as the report address and to pick
# the space), then the task. Nothing from the caller reaches argv or a shell except the
# resolved folder. $HC is the hc binary, $LAUNCH the fixed worker command.
refuse() {
  echo "refused: $*"
  exit 0
}
max_live=4 min_gap=20

IFS= read -r folder || refuse "no folder"
IFS= read -r caller || caller=
[[ $caller =~ ^t[0-9a-z]+$ ]] || caller=
brief=$(head -c 65536 | tr -d '\000')
[[ $brief == *[![:space:]]* ]] || refuse "empty task"

# A project folder: below a plain (not hidden) folder of $HOME, after symlinks.
home=$(realpath -e -- "$HOME")
dir=$(realpath -e -- "$folder" 2>/dev/null) || refuse "no such folder"
[ -d "$dir" ] || refuse "not a folder"
case $dir/ in
  "$home"/.*) refuse "hidden folders of the home are not project folders" ;;
  "$home"/?*/) ;;
  *) refuse "the folder must be a project folder under $home" ;;
esac

# Any hc call would start a core that isn't running, with this service's environment.
pgrep -u "$(id -u)" -f 'herdr-core serve' >/dev/null || refuse "no herdr-core is running"

# Outside what the sandbox can write (~/.local is read-only there).
state=$HOME/.local/state/opencode-worker
mkdir -p -m 700 "$state"
exec 9>"$state/lock"
flock -w 30 9 || refuse "busy, try again"
now=$(date +%s)
last=$(cat "$state/last" 2>/dev/null || echo 0)
((now - last >= min_gap)) || refuse "one worker per ${min_gap}s, try again shortly"
# Every open worker terminal counts, also one whose agent has exited.
live=$("$HC" ls --json | jq '[(if type == "array" then . else .terminals end)[]
  | select(.state == "live" and ((.name // "") | startswith("ocw-")))] | length')
((live < max_live)) || refuse "$live worker terminals are open (limit $max_live): close finished ones first"

find "$state" -name '*.md' -mtime +14 -delete
file=$(mktemp "$state/XXXXXXXX.md")
{
  printf '%s\n' "$brief"
  if [ -n "$caller" ]; then
    printf '\n## Report back\nWhen done or stuck, run: hc send %s "<one-line summary>"\n' "$caller"
  fi
} >"$file"

# The tab goes into the caller's Herdr space. An id Herdr doesn't know makes a new one.
space=
if [ -n "$caller" ]; then
  space=$(jq -r --arg t "$caller" 'first(."herdr-app".value.spaces[]
    | select(any(.tabs[].root | ..; type == "object" and .terminal? == $t)) | .id) // ""' \
    "$HOME/.local/state/herdr-core/default/docs.json" 2>/dev/null) || space=
fi
space=${space:-opencode-workers}

echo "$now" >"$state/last"
out=$("$HC" run --bg --no-parent --no-notify --json --cwd "$dir" \
  --name "ocw-$((now % 1000000))" --label "herdr.space=$space" -- "$LAUNCH" 9>&-) || refuse "hc run failed"
terminal=$(jq -r .address <<<"$out")
exec 9>&-

# Typed once the plan agent is on screen: `opencode --prompt` submits before the
# config is loaded, on the wrong agent and model.
for ((i = 0; i < 80; i++)); do
  if "$HC" read "$terminal" --lines 0 2>/dev/null | grep -q 'Plan · '; then
    "$HC" send "$terminal" "Read $file and do the task it describes." >/dev/null || break
    echo "started $terminal"
    exit 0
  fi
  sleep 0.5
done
echo "failed: terminal $terminal opened, but the task was not sent (saved in $file). Ask the user to look at it."
