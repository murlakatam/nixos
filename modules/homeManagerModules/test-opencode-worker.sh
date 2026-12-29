#!/usr/bin/env bash
# bash test-opencode-worker.sh : a fake hc, no real terminals.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
export HOME=$d/home HC=$d/hc LAUNCH=/fixed/launch
mkdir -p "$HOME/proj/a b" "$HOME/.ssh" "$HOME/.local/state/herdr-core/default" "$d/bin" "$d/outside"
ln -s "$HOME/.ssh" "$HOME/proj/sneaky"
ln -s "$d/outside" "$HOME/proj/out"
echo '{"herdr-app":{"value":{"spaces":[{"id":"sp1","tabs":[{"root":{"children":[{"content":{"terminal":"t7"}}]}}]}]}}}' \
  >"$HOME/.local/state/herdr-core/default/docs.json"
cat >"$HC" <<'FAKE'
#!/usr/bin/env bash
d=$(dirname "$0")
if [ "$1" = ls ]; then
  cat "$d/ls" 2>/dev/null || echo '[]'
elif [ "$1" = read ]; then
  cat "$d/screen" 2>/dev/null || echo '  Plan · Claude Opus'
elif [ "$1" = send ]; then
  printf '%s|%s\n' "$2" "$3" >"$d/sent"
else
  printf '%s\n' "$@" >"$d/argv"
  echo '{"address":"t9"}'
fi
FAKE
printf '#!/usr/bin/env bash\nexit 0\n' >"$d/bin/pgrep"
chmod +x "$HC" "$d/bin/pgrep"
run() {
  rm -f "$HOME/.local/state/opencode-worker/last" "$d/argv"
  printf '%s\n%s\n%s' "$1" "$2" "$3" | PATH="$d/bin:$PATH" bash "$here/opencode-worker.sh"
}
fail() {
  echo "FAIL: $*"
  exit 1
}

# shellcheck disable=SC2016
task='--auto; $(touch '"$d"'/pwned) `id`'
[ "$(run "$HOME/proj/a b" t7 "$task")" = "started t9" ] || fail start
file=$(echo "$HOME"/.local/state/opencode-worker/*.md)
[ "$(cat "$d/sent")" = "t9|Read $file and do the task it describes." ] || fail send
[ "$(head -n1 "$file")" = "$task" ] && grep -q 'hc send t7 ' "$file" || fail brief
[ ! -e "$d/pwned" ] || fail "task ran"
[ "$(sed "s/^ocw-[0-9]*$/NAME/" "$d/argv")" = "$(printf '%s\n' run --bg --no-parent --no-notify --json --cwd "$HOME/proj/a b" --name NAME --label herdr.space=sp1 -- /fixed/launch)" ] ||
  fail "argv: $(cat "$d/argv")"

# Unknown or forged caller: a space of its own, and no report address from a forged one.
run "$HOME/proj" 't8' hi >/dev/null
grep -qx herdr.space=opencode-workers "$d/argv" || fail fallback
run "$HOME/proj" 't7; rm' hi >/dev/null
! grep -q 'hc send' "$(sed 's/^[^|]*|Read \(.*\) and do.*/\1/' "$d/sent")" || fail "forged caller"

for folder in "$HOME" "$HOME/.ssh" "$HOME/proj/sneaky" "$HOME/proj/out" "$HOME/proj/../.ssh" /etc "$HOME/nope" --help ''; do
  case "$(run "$folder" t7 hi)" in refused*) ;; *) fail "accepted folder: $folder" ;; esac
  [ ! -e "$d/argv" ] || fail "launched for: $folder"
done
case "$(run "$HOME/proj" t7 '  ')" in refused*) ;; *) fail "empty task" ;; esac

# Rate limit, then the cap on open worker terminals.
run "$HOME/proj" t7 hi >/dev/null
case "$(printf '%s\nt7\nhi' "$HOME/proj" | PATH="$d/bin:$PATH" bash "$here/opencode-worker.sh")" in
  refused*) ;; *) fail "no rate limit" ;;
esac
jq -nc '[range(4) | {state: "live", name: "ocw-\(.)"}]' >"$d/ls"
case "$(run "$HOME/proj" t7 hi)" in refused*) ;; *) fail "no cap" ;; esac
rm "$d/ls"
# The plan agent never shows: nothing is typed.
echo '  Build · other' >"$d/screen"
rm "$d/sent"
printf '#!/usr/bin/env bash\n' >"$d/bin/sleep"
chmod +x "$d/bin/sleep"
case "$(run "$HOME/proj" t7 hi)" in failed:*) ;; *) fail "no plan screen" ;; esac
[ ! -e "$d/sent" ] || fail "typed without the plan agent"
echo ok
