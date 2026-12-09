# langrepack-web: read-only phone page over the langrepack queue, at http://mediabox.<tailnet>/langrepack.
# Tailnet only (tailscale serve, never Funnel). The app listens on a 0600 unix socket that only tailscaled (root)
# reaches, and serves only the node owner's Tailscale-User-Login, resolved at start (never committed: public repo).
# Plain HTTP on the tailnet (WireGuard-encrypted): the tailnet has no HTTPS certificates enabled.
{
  config,
  pkgs,
  ...
}: let
  web = pkgs.writers.writePython3Bin "langrepack-web" {flakeIgnore = ["E501"];} (builtins.readFile ./langrepack/web.py);
  tailscale = "${config.services.tailscale.package}/bin/tailscale";
  run = "/run/langrepack-web";
  # root, before the sandboxed app starts: the allowed identity = this node's owner. Fails (and retries) while
  # tailscaled is not up yet, or if the node were tagged (no owner): fail closed.
  owner = pkgs.writeShellScript "langrepack-web-owner" ''
    set -euo pipefail
    ${tailscale} status --json | ${pkgs.jq}/bin/jq -er '.User[(.Self.UserID|tostring)].LoginName // empty' > ${run}/allowed.tmp
    chmod 0644 ${run}/allowed.tmp
    mv ${run}/allowed.tmp ${run}/allowed
  '';
in {
  users.users.langrepack-web = {
    isSystemUser = true;
    group = "media";
    description = "langrepack read-only web page";
  };

  systemd.services.langrepack-web = {
    description = "langrepack read-only web page (behind tailscale serve)";
    wantedBy = ["multi-user.target"];
    after = ["tailscaled.service"];
    wants = ["tailscaled.service"];
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig = {
      ExecStartPre = "+${owner}";
      ExecStart = "${web}/bin/langrepack-web";
      User = "langrepack-web";
      Group = "media";
      RuntimeDirectory = "langrepack-web";
      Restart = "on-failure";
      RestartSec = 30;
      # read-only everywhere (jobs/ and logs/ included); only its runtime dir is writable
      ProtectSystem = "strict";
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
