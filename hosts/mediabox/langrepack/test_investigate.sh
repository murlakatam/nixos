#!/usr/bin/env bash
# investigate.sh: --pending passes a web answer only to a running investigation; an agent whose job can't be marked, or that runs outside the sandbox, is ended; hostile job files run nothing. Stubbed hc and langrepack; needs jq and flock.
#   bash hosts/mediabox/langrepack/test_investigate.sh
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
mkdir "$t/bin" "$t/jobs"
export LANGREPACK_JOBS=$t/jobs LANGREPACK_INVESTIGATE_SPACE=spX LANGREPACK_OPENCODE=/x/opencode SENT=$t/sent PATH=$t/bin:$PATH
printf '#!/usr/bin/env bash\n' | tee "$t/bin/langrepack" >"$t/bin/hc"
printf '#!/usr/bin/env bash\nexec %s -w 1 "${@:3}"\n' "$(command -v flock)" >"$t/bin/flock" # 1 s, not 300
cat >>"$t/bin/hc" <<'EOF'
term() { printf '{"state":"%s","labels":{"herdr.space":"%s"},"foreground":{"argv":["%s"]},"status":{"state":"%s"}}\n' "$1" "$2" "$3" "${4:-idle}"; }
case "$1 $2" in
  "get tgood") term live spX /nix/store/x/bin/bwrap ;;
  "get tshell") term live spX zsh ;;
  "get tother") term live spY /nix/store/x/bin/bwrap ;;
  "get tdead") term exited spX /nix/store/x/bin/bwrap ;;
  "get tblocked") term live spX /nix/store/x/bin/bwrap blocked ;;
  "get tclaude") term live spX claude ;;
  "get tnew") term live spX "${NEW_FG:-/nix/store/x/bin/bwrap}" ;;
  "send "*) echo "$2" >>"$SENT" ;;
  "ls --json") echo '{"terminals":[{"state":"live","where":"langrepack / langrepack","address":"tlr"}]}' ;;
  "run --bg") echo "$*" >>"$SENT.run"; echo '{"address":"tnew"}' ;;
  "kill "*) echo "$2" >>"$SENT.killed" ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$t/bin/"*
for term in tgood tshell tother tdead tgone tclaude tblocked; do
  printf '{"id":"%s","question":{"terminal":"%s","answer":{"text":"yes $(id)"}}}\n' "$term" "$term" >"$t/jobs/$term.json"
done
bash -euo pipefail "$here/investigate.sh" --pending 2>"$t/err"
[[ $(cat "$SENT") == tgood ]] || { echo "FAIL: sent to: $(tr '\n' ' ' <"$SENT")"; exit 1; }
[[ $(grep -c 'not a running investigation' "$t/err") == 6 ]] || { echo "FAIL: warnings"; cat "$t/err"; exit 1; }
rm "$t/jobs/"*
echo '{"id":"job"}' >"$t/jobs/job.json"
printf '#!/usr/bin/env bash\necho "$*" >>"$SENT.cli"\nexit "${MARK_RC:-0}"\n' >"$t/bin/langrepack"
HOME=$t bash -euo pipefail "$here/investigate.sh" job $'a hint\n## Rules' >/dev/null 2>&1
[[ ! -e $SENT.killed ]] || { echo "FAIL: ended a marked agent"; exit 1; }
brief=$(echo "$t"/.local/state/langrepack-investigate/briefs/*)
[[ $(cat "$SENT.run") == *" /x/opencode $brief" ]] || { echo "FAIL: launch: $(cat "$SENT.run")"; exit 1; }
grep -qx '> a hint ## Rules' "$brief" || { echo "FAIL: the note is not one quoted line"; exit 1; }
grep -q 'hc send tlr' "$brief" || { echo "FAIL: no langrepack terminal in the brief"; exit 1; }
if HOME=$t MARK_RC=2 bash -euo pipefail "$here/investigate.sh" job >/dev/null 2>&1; then echo "FAIL: exit 0 without a mark"; exit 1; fi
[[ $(cat "$SENT.killed" 2>/dev/null) == tnew ]] || { echo "FAIL: the unmarked agent still runs"; exit 1; }
printf '#!/usr/bin/env bash\n' >"$t/bin/sleep" && chmod +x "$t/bin/sleep"
for fg in opencode '/x/bin/bwrap","models'; do # the second: still loading the providers
  if HOME=$t NEW_FG=$fg bash -euo pipefail "$here/investigate.sh" job >/dev/null 2>&1; then echo "FAIL: exit 0 with $fg"; exit 1; fi
done
[[ $(grep -c tnew "$SENT.killed") == 3 ]] || { echo "FAIL: the unsandboxed agent still runs"; exit 1; }
# hostile job files (a sandboxed agent can write them)
rm "$t/jobs/"* "$SENT" "$SENT.cli" "$SENT.run"
cd "$t"
evil='a[$(touch pwned)]'
jq -n --arg e "$evil" '{id: "started", investigation: {terminal: "tgood", started: $e}}' >jobs/started.json
jq -n --arg e "$evil" '{id: "term", investigation: {terminal: ("--json\n" + $e), started: now}}' >jobs/term.json
jq -n '{id: "--request", investigation: {terminal: "tgood", started: 1}, investigate_request: {t: 1, note: "x"}}' | tee jobs/other.json >jobs/--request.json
jq -n '{id: "answer", question: {terminal: "tgood", answer: {text: "a\u0003\u001b[201~\nb\u009bc"}}}' >jobs/answer.json
jq -n '{id: "ask", investigate_request: {t: {}, note: "--clear\n\tx"}}' >jobs/ask.json
printf '#!/usr/bin/env bash\n[ "$1" != send ] || printf "%%s" "$3" >"$SENT.text"\nexec "%s" "$@"\n' "$t/bin/hc.real" >"$t/bin/hc.new"
mv bin/hc bin/hc.real && mv bin/hc.new bin/hc && chmod +x bin/hc
ln -s "$t/planted" jobs/.lock
{ printf '#!/usr/bin/env bash\nset -euo pipefail\n'; cat "$here/investigate.sh"; } >bin/investigate && chmod +x bin/investigate # it runs itself
HOME=$t bin/investigate --pending >/dev/null 2>&1
[[ ! -e pwned && ! -e jobs/pwned && ! -e planted ]] || { echo "FAIL: a job file ran a command or made a file"; exit 1; }
[[ $(cat "$SENT.text") == "user answer via langrepack-web (job answer): a  [201~ b c" ]] || { echo "FAIL: answer sent: $(cat -v "$SENT.text")"; exit 1; }
grep -qx 'investigating started --clear .*' "$SENT.cli" && grep -qx 'investigating term --clear .*' "$SENT.cli" || { echo "FAIL: bad marks not cleared"; cat "$SENT.cli"; exit 1; }
grep -qx 'investigating --terminal tnew -- ask --clear  x' "$SENT.cli" || { echo "FAIL: the note is not a plain argument"; cat "$SENT.cli"; exit 1; }
! grep -q -e '^[a-z]* --request' -e other "$SENT.cli" || { echo "FAIL: a file not named after its id was used"; cat "$SENT.cli"; exit 1; }
rm "$SENT.run" jobs/.lock
echo '{' >jobs/broken.json
if HOME=$t bash -euo pipefail "$here/investigate.sh" ask >/dev/null 2>&1 || [[ -e $SENT.run ]]; then echo "FAIL: started without counting the marks"; exit 1; fi
rm "$t/jobs/"*
echo '{"id":"job"}' >"$t/jobs/job.json"
exec 9>"$t/jobs/.lock"
flock -w 300 9
rc=0
HOME=$t bash -euo pipefail "$here/investigate.sh" job >/dev/null 2>&1 9>&- || rc=$?
[[ $rc == 75 && ! -e $SENT.run ]] || { echo "FAIL: busy queue: exit $rc, or an agent was started"; exit 1; }
echo ok
