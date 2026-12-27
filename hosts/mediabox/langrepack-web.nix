# langrepack-web: phone page over the langrepack queue, at http://mediabox.<tailnet>/langrepack. Buttons (order,
# exempt/unexempt, nudge request) POST with same-origin + token checks and run the langrepack CLI (queue lock).
# Tailnet only (tailscale serve, never Funnel). The app listens on a 0600 unix socket that only tailscaled (root)
# reaches, and serves only the laptop owner's Tailscale-User-Login, resolved at start (never committed: public repo).
# Plain HTTP on the tailnet (WireGuard-encrypted): the tailnet has no HTTPS certificates enabled.
{
  config,
  pkgs,
  ...
}: let
  web = pkgs.writers.writePython3Bin "langrepack-web" {flakeIgnore = ["E501"];} (builtins.readFile ./langrepack/web.py);
  tailscale = "${config.services.tailscale.package}/bin/tailscale";
  run = "/run/langrepack-web";
  # root, before the sandboxed app starts: the allowed identity = whoever owns proartp16 (this node is tagged,
  # so it has no owner of its own). Fails (and retries) while tailscaled is not up yet: fail closed.
  owner = pkgs.writeShellScript "langrepack-web-owner" ''
    set -euo pipefail
    ${tailscale} status --json | ${pkgs.jq}/bin/jq -er '([.Peer[] | select(.DNSName | startswith("proartp16.")) | .UserID][0] | tostring) as $u | .User[$u].LoginName // empty' > ${run}/allowed.tmp
    chmod 0644 ${run}/allowed.tmp
    mv ${run}/allowed.tmp ${run}/allowed
  '';
in {
  users.users.langrepack-web = {
    isSystemUser = true;
    group = "media";
    description = "langrepack web page";
  };

  systemd.services.langrepack-web = {
    description = "langrepack web page (behind tailscale serve)";
    wantedBy = ["multi-user.target"];
    after = ["tailscaled.service"];
    wants = ["tailscaled.service"];
    unitConfig.StartLimitIntervalSec = 0;
    environment.LANGREPACK_BIN = "/run/current-system/sw/bin/langrepack";
    serviceConfig = {
      ExecStartPre = "+${owner}";
      ExecStart = "${web}/bin/langrepack-web";
      User = "langrepack-web";
      Group = "media";
      UMask = "0002";
      RuntimeDirectory = "langrepack-web";
      Restart = "on-failure";
      RestartSec = 30;
      # Read-only everywhere but jobs/: buttons run the langrepack CLI (queue lock, job files only). No arr-tools
      # access: a nudge is only requested here, the timer's tick does it.
      ProtectSystem = "strict";
      ReadWritePaths = ["/srv/media/Transmission/repack/jobs"];
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      PrivateNetwork = true; # unix socket only: tailscaled connects to it by path
      RestrictAddressFamilies = ["AF_UNIX"];
      IPAddressDeny = "any";
      NoNewPrivileges = true;
      CapabilityBoundingSet = "";
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectKernelLogs = true;
      ProtectControlGroups = true;
      ProtectClock = true;
      ProtectHostname = true;
      ProtectProc = "invisible";
      RestrictNamespaces = true;
      RestrictRealtime = true;
      RestrictSUIDSGID = true;
      LockPersonality = true;
      MemoryDenyWriteExecute = true;
      SystemCallArchitectures = "native";
      SystemCallFilter = ["@system-service" "~@privileged"];
    };
  };

  # Declarative serve entry for /langrepack only: other serve paths, if anyone adds them, are left alone.
  systemd.services.langrepack-web-serve = {
    description = "tailscale serve /langrepack -> langrepack-web (tailnet only)";
    wantedBy = ["multi-user.target"];
    after = ["tailscaled.service" "langrepack-web.service"];
    wants = ["tailscaled.service" "langrepack-web.service"];
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Restart = "on-failure";
      RestartSec = 30;
      ExecStart = "${tailscale} serve --bg --yes --http=80 --set-path=/langrepack unix:${run}/web.sock";
      ExecStop = "${tailscale} serve --yes --http=80 --set-path=/langrepack off";
    };
  };
}
