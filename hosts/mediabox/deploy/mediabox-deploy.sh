# mediabox-deploy <sha|main>: switch mediabox to a pushed origin/main commit, root only.
# Runs as the oneshot unit mediabox-deploy@<sha|main>.service (see ../deploy.nix).
#   1. fetch origin/main into a root-owned clone; refuse unless <sha> is its head (main = head)
#   2. build the toplevel from that pinned rev (not from any user-writable tree)
#   3. switch-to-configuration test (activate, boot default unchanged)
#   4. health check: units active, sshd listening on LAN + tailnet, gateway, tailnet, internet
#   5. pass: set the system profile and switch (new boot default); fail: activate the previous
#      system again. If this unit dies between 3 and 5, ExecStopPost (--rollback) does that.
# Log: $LOGS_DIRECTORY/deploy.log and the journal.
set -euo pipefail

state=${STATE_DIRECTORY:?}
clone=$state/nixos
pending=$state/rollback-to
boot_default=$state/boot-default # the old one, while this deploy has changed it
profile=/nix/var/nix/profiles/system
log=${LOGS_DIRECTORY:?}/deploy.log

note() {
  echo "$*"
  printf '%s %s\n' "$(date -Iseconds)" "$*" >>"$log"
}

if [ "$(id -u)" -ne 0 ]; then
  echo "must run as root" >&2
  exit 77
fi

# switch-to-configuration exits 4 for any failed unit: a langrepack run that crashed must not block every deploy.
reset_langrepack() {
  systemctl reset-failed langrepack.service langrepack-recheck.service || true
}

# Return to the system that was running before, and to the old boot default if the final switch had begun to change it.
rollback() {
  local prev old
  prev=$(cat "$pending")
  if [ -f "$boot_default" ]; then
    old=$(cat "$boot_default")
    # not a "rollback: ..." line: the deploy bot takes those for the result
    { nix-env -p "$profile" --set "$old" && "$old/bin/switch-to-configuration" boot; } ||
      note "could not restore the boot default $old"
  fi
  note "rollback: activating $prev ($1)"
  reset_langrepack
  "$prev/bin/switch-to-configuration" test || note "rollback: switch-to-configuration test failed"
  rm -f "$pending" "$boot_default"
}

if [ "${1:-}" = "--rollback" ]; then
  # ExecStopPost: only acts if a test activation was left unconfirmed. While another instance
  # holds the lock, the pending file is that running deploy's: leave it alone.
  exec 9>"$state/lock"
  flock -n 9 || exit 0
  [ -f "$pending" ] && rollback "unit stopped mid-deploy (result: ${SERVICE_RESULT:-?})"
  exit 0
fi

want=${1:-}
if [ "$want" != main ] && ! [[ $want =~ ^[0-9a-f]{40}$ ]]; then
  echo "usage: mediabox-deploy <40-hex sha | main>" >&2
  exit 64
fi

exec 9>"$state/lock"
# Wait, never refuse: a unit failing now would make the running deploy's switch-to-configuration
# exit 4, which rolls it back.
flock 9

if [ ! -d "$clone/.git" ]; then
  git clone -q --no-checkout "$REPO_URL" "$clone"
fi
git -C "$clone" fetch -q origin main
head=$(git -C "$clone" rev-parse refs/remotes/origin/main)
[ "$want" = main ] && want=$head
if [ "$want" != "$head" ]; then
  note "refused $want: origin/main is $head"
  exit 65
fi

note "build $want"
out=$(nix build --no-link --print-out-paths \
  "git+file://$clone?rev=$want#nixosConfigurations.mediabox.config.system.build.toplevel")
prev=$(readlink -f /run/current-system)
if [ "$out" = "$prev" ]; then
  note "ok $want: already running $out"
  exit 0
fi

rm -f "$boot_default"
echo "$prev" >"$pending"
note "test-activate $want: $out (previous $prev)"
reset_langrepack
if ! "$out/bin/switch-to-configuration" test; then
  rollback "switch-to-configuration test failed"
  exit 1
fi

# Every check must pass in the same round; rounds every 10 s until the deadline.
healthy() {
  local u a lan ts gw
  [ "$(readlink -f /run/current-system)" = "$out" ] || { echo "current-system is not $out"; return 1; }
  for u in $HEALTH_UNITS; do
    systemctl is-active -q "$u" || { echo "unit $u not active"; return 1; }
  done
  lan=$(ip -4 -o addr show dev "$LAN_IF" | awk '{sub("/.*", "", $4); print $4; exit}')
  ts=$(tailscale ip -4)
  for a in "$lan" "$ts"; do
    timeout 3 bash -c "exec 3<>/dev/tcp/$a/22" || { echo "sshd not reachable on $a:22"; return 1; }
  done
  gw=$(ip -4 route show default | awk '{print $3; exit}')
  ping -c1 -W3 "$gw" >/dev/null || { echo "gateway $gw unreachable"; return 1; }
  tailscale status --json --peers=false | jq -e '.BackendState == "Running" and .Self.Online' >/dev/null ||
    { echo "tailscale not online"; return 1; }
  curl -sf -m 10 -o /dev/null https://github.com || { echo "github.com unreachable"; return 1; }
}

sleep 15
deadline=$((SECONDS + HEALTH_TIMEOUT))
until why=$(healthy); do
  if [ "$SECONDS" -ge "$deadline" ]; then
    rollback "health check failed: $why"
    exit 1
  fi
  sleep 10
done

readlink -f "$profile" >"$boot_default"
nix-env -p "$profile" --set "$out"
reset_langrepack
"$out/bin/switch-to-configuration" switch
rm -f "$pending" "$boot_default"
note "ok $want: switched to $out"
