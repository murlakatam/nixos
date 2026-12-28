#!/usr/bin/env bash
# Behaviour tests for the BUILT mediabox-deploy script, run as eugene on mediabox (needs a local
# sshd on :22 for the "reachable" case). Root-only and machine-changing commands are stubbed
# (id, readlink of /run/current-system, nix, nix-env, systemctl, ip, tailscale, ping, curl, sleep);
# everything else (bash, timeout, git, flock, jq, awk, coreutils) must come from the script's own
# runtimeInputs: PATH is stubs + runtimeInputs only, so a missing runtime dependency fails here.
#   bin=$(grep -o '/nix/store/[^ ]*-mediabox-deploy/bin/mediabox-deploy' \
#     "$(nix build .#nixosConfigurations.mediabox.config.system.build.toplevel --no-link --print-out-paths)"/etc/systemd/system/mediabox-deploy@.service)
#   hosts/mediabox/deploy/test-mediabox-deploy.sh "$bin"
set -euo pipefail
bin=${1:?usage: test-mediabox-deploy.sh /nix/store/...-mediabox-deploy/bin/mediabox-deploy}
shell=$(head -1 "$bin" | cut -c3-)
rt=$(sed -n 's/^export PATH="\(.*\):\$PATH"$/\1/p' "$bin")
[ -n "$rt" ] || { echo "no runtimeInputs PATH line in $bin"; exit 2; }

t=$(mktemp -d)
trap 'rm -rf "$t"' EXIT
mkdir -p "$t/stub" "$t/state" "$t/logs" "$t/prev/bin" "$t/new/bin" "$t/other/bin"
grep -v '^export PATH=' "$bin" >"$t/deploy" # PATH is set below instead

# A one-commit origin with a main branch.
git init -q --bare "$t/repo.git"
git -C "$t" clone -q repo.git w 2>/dev/null
git -C "$t/w" -c user.name=t -c user.email=t@t commit -q --allow-empty -m one
git -C "$t/w" push -q origin HEAD:main
sha=$(git -C "$t/w" rev-parse HEAD)

stub() { printf '#!%s\nPATH=${PATH#*:}\n%s\n' "$shell" "$2" >"$t/stub/$1"; chmod +x "$t/stub/$1"; }
stub id 'echo 0'
stub readlink "[ \"\$2\" = /run/current-system ] && exec cat $t/current; [ \"\$2\" = /nix/var/nix/profiles/system ] && exec cat $t/profile; exec readlink \"\$@\""
stub nix "echo $t/new"
stub nix-env "echo \"nix-env \$*\" >>$t/calls; echo \"\$4\" >$t/profile"
for c in ping curl; do stub "$c" "echo \"$c \$*\" >>$t/calls"; done
stub sleep ':'
stub systemctl "[ \"\$1\" = reset-failed ] || exit 0; echo \"\$*\" >>$t/calls; exit 1" # its failure must not matter
stub ip 'case "$*" in *addr*) echo "2: lan0    inet $LAN_ADDR/24 scope global lan0";; *route*) echo "default via 127.0.0.1 dev lan0";; esac'
stub tailscale 'case "$1" in ip) echo 127.0.0.1;; status) echo "{\"BackendState\":\"Running\",\"Self\":{\"Online\":$TS_ONLINE}}";; esac'
for g in prev new other; do
  printf '#!%s\nPATH=${PATH#*:}\necho "%s $1" >>%s/calls\n[ "%s" = new ] && [ -n "${NEW_STC_RC:-}" ] && exit "$NEW_STC_RC"\n[ "%s $1" = "new ${NEW_FAILS:-}" ] && exit 4\n[ "$1" = boot ] || echo %s >%s/current\n' \
    "$shell" "$g" "$t" "$g" "$g" "$t/$g" "$t" >"$t/$g/bin/switch-to-configuration"
  chmod +x "$t/$g/bin/switch-to-configuration"
done

fails=0
# run <name> <expected exit> <expected current> <expected calls> <arg> [VAR=value...]
run() {
  local name=$1 want_rc=$2 want_cur=$3 want_calls=$4 arg=$5 rc cur calls profile
  shift 5
  echo "$t/${CURRENT:-prev}" >"$t/current"
  echo "$t/${PROFILE:-prev}" >"$t/profile"
  : >"$t/calls"
  rc=0
  env -i PATH="$t/stub:$rt" STATE_DIRECTORY="$t/state" LOGS_DIRECTORY="$t/logs" REPO_URL="$t/repo.git" \
    LAN_IF=lan0 HEALTH_UNITS=sshd.service HEALTH_TIMEOUT=0 LAN_ADDR=127.0.0.1 TS_ONLINE=true "$@" \
    "$shell" "$t/deploy" "$arg" >"$t/out" 2>&1 || rc=$?
  cur=$(basename "$(cat "$t/current")")
  profile=$(basename "$(cat "$t/profile")")
  calls=$({ grep -v '^ping\|^curl' "$t/calls" || true; } | sed 's/^nix-env .*/nix-env/' | paste -sd';')
  if [ "$rc" = "$want_rc" ] && [ "$cur" = "$want_cur" ] && [ "$calls" = "$want_calls" ] && [ "$(cat "$t/state/rollback-to" 2>/dev/null)" = "${PENDING:-}" ] &&
    [ "$profile" = "${WANT_PROFILE:-$want_cur}" ] && [ "$(basename "$(cat "$t/state/boot-default" 2>/dev/null)")" = "${SAVED:-}" ]; then
    echo "PASS $name"
  else
    echo "FAIL $name: rc=$rc current=$cur profile=$profile calls=[$calls]"
    sed 's/^/    /' "$t/out"
    fails=$((fails + 1))
  fi
}

run "bad argument refused" 64 prev "" 'x;rm'
run "sha that is not origin/main's head refused" 65 prev "" 0000000000000000000000000000000000000000
run "happy path: test, health, profile, switch" 0 new "reset-failed langrepack.service;new test;nix-env;new switch" "$sha"
CURRENT=new PROFILE=new run "already running: no activation" 0 new "" main
run "sshd unreachable -> rollback" 1 prev "reset-failed langrepack.service;new test;prev test" main LAN_ADDR=192.0.2.1
run "tailscale offline -> rollback" 1 prev "reset-failed langrepack.service;new test;prev test" main TS_ONLINE=false
run "test activation fails -> rollback" 1 prev "reset-failed langrepack.service;new test;prev test" main NEW_STC_RC=1

# ExecStopPost after a crash between test and switch.
echo "$t/prev" >"$t/state/rollback-to"
CURRENT=new run "ExecStopPost --rollback re-activates previous" 0 prev "prev test" --rollback
PROFILE=other WANT_PROFILE=other run "health check fails, other boot default: left alone" 1 prev "reset-failed langrepack.service;new test;prev test" main TS_ONLINE=false
PENDING="$t/prev" PROFILE=other WANT_PROFILE=new SAVED=other run "final switch fails: left to ExecStopPost" 4 new "reset-failed langrepack.service;new test;nix-env;new switch" main NEW_FAILS=switch
CURRENT=new PROFILE=new WANT_PROFILE=other run "ExecStopPost --rollback restores that boot default" 0 prev "nix-env;other boot;prev test" --rollback
echo "$t/other" >"$t/state/boot-default" # left by a crash
PROFILE=prev WANT_PROFILE=prev run "a new deploy forgets an old saved boot default" 1 prev "reset-failed langrepack.service;new test;prev test" main TS_ONLINE=false
run "ExecStopPost --rollback with nothing pending is a no-op" 0 prev "" --rollback

exec 9>"$t/state/lock"
flock 9
echo "$t/prev" >"$t/state/rollback-to"
CURRENT=new PROFILE=new PENDING="$t/prev" run "ExecStopPost --rollback leaves a running deploy alone" 0 new "" --rollback
rm "$t/state/rollback-to"
(command sleep 3; flock -u 9) &
run "concurrent deploy waits for the lock" 0 new "reset-failed langrepack.service;new test;nix-env;new switch" main
exec 9>&-

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
