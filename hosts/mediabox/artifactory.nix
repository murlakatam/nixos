# artifactory: agents on the tailnet POST an HTML file and get a URL with a random UUID that renders it, at
# http://mediabox.<tailnet>:8090/, plus a key to replace it. Tailnet only (tailscale serve, never Funnel); how to publish: the artifactory skill.
# Uploaded pages are untrusted and run scripts in the user's browser, so they get their own port (another origin than
# /langrepack on port 80, which trusts the owner's Tailscale identity), a CSP sandbox and no network access.
# Anyone on the tailnet can upload; only who has the URL can read, only who has its key can replace, only who has its
# comment link (made on request at publish) can comment.
# Nothing is ever deleted: at 2 GB uploads get 507.
{
  config,
  pkgs,
  ...
}: let
  port = 8090;
  app = pkgs.writers.writePython3Bin "artifactory" {flakeIgnore = ["E501"];} (builtins.readFile ./artifactory/artifactory.py);
  # The unit's binary only exists once the test passed.
  tested = pkgs.runCommand "artifactory-tested" {} ''
    cp ${./artifactory/artifactory.py} artifactory.py
    cp ${./artifactory/test_artifactory.py} test_artifactory.py
    ${pkgs.python3}/bin/python3 test_artifactory.py
    ln -s ${app} $out
  '';
  tailscale = "${config.services.tailscale.package}/bin/tailscale";
in {
  users.groups.artifactory = {};
  users.users.artifactory = {
    isSystemUser = true;
    group = "artifactory";
    description = "artifactory HTML drop";
  };

  systemd.services.artifactory = {
    description = "artifactory HTML drop (behind tailscale serve)";
    wantedBy = ["multi-user.target"];
    environment.ARTIFACTORY_URL = "http://mediabox.tail328048.ts.net:${toString port}";
    serviceConfig = {
      ExecStart = "${tested}/bin/artifactory";
      User = "artifactory";
      Group = "artifactory";
      UMask = "0077";
      StateDirectory = "artifactory";
      StateDirectoryMode = "0700";
      RuntimeDirectory = "artifactory";
      Restart = "on-failure";
      RestartSec = 30;
      MemoryMax = "512M";
      TasksMax = 64;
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

  # Declarative serve entry for this port only: other serve entries are left alone.
  systemd.services.artifactory-serve = {
    description = "tailscale serve :${toString port} -> artifactory (tailnet only)";
    wantedBy = ["multi-user.target"];
    after = ["tailscaled.service" "artifactory.service"];
    wants = ["tailscaled.service" "artifactory.service"];
    unitConfig.StartLimitIntervalSec = 0;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Restart = "on-failure";
      RestartSec = 30;
      ExecStart = "${tailscale} serve --bg --yes --http=${toString port} unix:/run/artifactory/web.sock";
      ExecStop = "${tailscale} serve --yes --http=${toString port} off";
    };
  };
}
