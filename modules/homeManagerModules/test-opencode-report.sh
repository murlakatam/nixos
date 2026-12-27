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
         {"address":"t3","state":"live","status":"idle"},
         {"address":"t4","agent":"zsh","state":"live"}]'
else
  printf '%s|%s\n' "$2" "$3" >>"$(dirname "$0")/sent"
fi
FAKE
chmod +x "$d/hc"
run() { printf '%s\n%b' "$1" "$2" | HC_LS_SEND="$d/hc" bash "$here/opencode-report.sh"; }

[ "$(run t1 '!rm -rf x\nsecond\033line')" = sent ]
[ "$(cat "$d/sent")" = 't1|[report from sandboxed opencode] !rm -rf x second line' ]
for target in m/t2 t3 t4 t9 '' 't1 extra'; do
  case "$(run "$target" hi)" in refused*) ;; *) echo "accepted: $target"; exit 1 ;; esac
done
[ "$(wc -l <"$d/sent")" = 1 ]

# The tailnet listener: one peer, its own label, local terminals only.
export REPORT_FROM=100.0.0.2 REPORT_LABEL=mediabox
sed -i 's|{"address":"t3",|{"address":"m/t5","agent":"codex","state":"live","status":"idle"},&|' "$d/hc"
[ "$(REMOTE_ADDR=100.0.0.2 run t1 hi)" = sent ]
[ "$(tail -n1 "$d/sent")" = 't1|[report from mediabox] hi' ]
for from in 100.0.0.3 ''; do
  case "$(REMOTE_ADDR=$from run t1 hi)" in refused*) ;; *) echo "accepted from: $from"; exit 1 ;; esac
done
case "$(REMOTE_ADDR=100.0.0.2 run m/t5 hi)" in refused*) ;; *) echo "accepted: m/t5"; exit 1 ;; esac
[ "$(wc -l <"$d/sent")" = 2 ]
echo ok
