#!/usr/bin/env bash
# bash test-opencode-report.sh : a fake hc, no real terminals.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
cat >"$d/hc" <<'FAKE'
#!/usr/bin/env bash
echo "$1" >>"$(dirname "$0")/calls"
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
# pgrep: a core runs unless no-core exists.
mkdir "$d/bin"
cat >"$d/bin/pgrep" <<'FAKE'
#!/usr/bin/env bash
[ ! -e "$(dirname "$0")/../no-core" ]
FAKE
chmod +x "$d/bin/pgrep"
run() { printf '%s\n%b' "$1" "$2" | PATH="$d/bin:$PATH" HC_LS_SEND="$d/hc" bash "$here/opencode-report.sh"; }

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

# No core on this machine: not one hc call, since that would start one with the
# broker's environment.
touch "$d/no-core"
n=$(wc -l <"$d/calls")
[ "$(REMOTE_ADDR=100.0.0.2 run t1 hi)" = "refused: no herdr-core is running on this machine, so the report was dropped" ]
[ "$(wc -l <"$d/calls")" = "$n" ] && [ "$(wc -l <"$d/sent")" = 2 ]
rm "$d/no-core"

# The sender's terminal, with its tab name when hc lists it. Never a way to other targets.
sed -i 's|{"address":"t3",|{"address":"mediabox/t3r","where":"artifactory / 1","agent":"opencode","state":"live","status":"idle"},&|' "$d/hc"
export REMOTE_ADDR=100.0.0.2
sent() {
  [ "$(run t1 "$1")" = sent ] && [ "$(tail -n1 "$d/sent")" = "t1|$2" ] || { echo "wrong: $(tail -n1 "$d/sent")"; exit 1; }
}
sent 'from=t3r\nhi\nthere' '[report from mediabox: artifactory / 1, t3r] hi there'
sent 'from=t9\nhi' '[report from mediabox: t9] hi'
sent 'from=t3r] !x\nhi' '[report from mediabox] from=t3r] !x hi'
sent 'from=m/t5\nhi' '[report from mediabox] from=m/t5 hi'
sent 'hi\nfrom=t3r' '[report from mediabox] hi from=t3r'
n=$(wc -l <"$d/sent")
case "$(run mediabox/t3r 'from=t3r\nhi')" in refused*) ;; *) echo "accepted: mediabox/t3r"; exit 1 ;; esac
[ "$(wc -l <"$d/sent")" = "$n" ]
echo ok
