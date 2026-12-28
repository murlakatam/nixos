#!/usr/bin/env bash
# investigate.sh --pending passes a web answer only to a running investigation. Stubbed hc and langrepack; needs jq.
#   bash hosts/mediabox/langrepack/test_investigate.sh
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
mkdir "$t/bin" "$t/jobs"
export LANGREPACK_JOBS=$t/jobs LANGREPACK_INVESTIGATE_SPACE=spX SENT=$t/sent PATH=$t/bin:$PATH
printf '#!/usr/bin/env bash\n' | tee "$t/bin/langrepack" >"$t/bin/hc"
cat >>"$t/bin/hc" <<'EOF'
term() { printf '{"state":"%s","labels":{"herdr.space":"%s"},"foreground":{"argv":["%s"]}}\n' "$@"; }
case "$1 $2" in
  "get tgood") term live spX claude ;;
  "get tshell") term live spX zsh ;;
  "get tother") term live spY claude ;;
  "get tdead") term exited spX claude ;;
  "send "*) echo "$2" >>"$SENT" ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$t/bin/"*
for term in tgood tshell tother tdead tgone; do
  printf '{"id":"job-%s","question":{"terminal":"%s","answer":{"text":"yes $(id)"}}}\n' "$term" "$term" >"$t/jobs/$term.json"
done
bash -euo pipefail "$here/investigate.sh" --pending 2>"$t/err"
[[ $(cat "$SENT") == tgood ]] || { echo "FAIL: sent to: $(tr '\n' ' ' <"$SENT")"; exit 1; }
[[ $(grep -c 'not a running investigation' "$t/err") == 4 ]] || { echo "FAIL: warnings"; cat "$t/err"; exit 1; }
echo ok
