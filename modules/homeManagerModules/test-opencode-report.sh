#!/usr/bin/env bash
# bash test-opencode-report.sh : a fake hc, no real terminals.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
cat >"$d/hc" <<'FAKE'
#!/usr/bin/env bash
if [ "$1" = ls ]; then
  echo '[{"address":"t1","agent":"claude-code","state":"live","status":"idle"},
         {"address":"m/t2","agent":"opencode","state":"live","status":"blocked"},
         {"address":"t3","state":"live","status":"idle"}]'
else
  printf '%s|%s\n' "$2" "$3" >>"$(dirname "$0")/sent"
fi
FAKE
chmod +x "$d/hc"
run() { printf '%s\n%b' "$1" "$2" | HC_LS_SEND="$d/hc" bash "$here/opencode-report.sh"; }

[ "$(run t1 '!rm -rf x\nsecond\033line')" = sent ]
[ "$(cat "$d/sent")" = 't1|[report from sandboxed opencode] !rm -rf x second line' ]
for target in m/t2 t3 t9 '' 't1 extra'; do
  case "$(run "$target" hi)" in refused*) ;; *) echo "accepted: $target"; exit 1 ;; esac
done
[ "$(wc -l <"$d/sent")" = 1 ]
echo ok
