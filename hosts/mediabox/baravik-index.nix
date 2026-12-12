# baravik-index: a local catalogue of baravik.org release topics (titles, info hashes), because the forum's own
# search misses words. A daily timer crawls as its own static user into /var/lib/baravik-index/index.sqlite;
# agents (eugene) and langrepack read it with `baravik-index search`. Everything stored is public: titles,
# first posts, info hashes and public tracker URLs (baravik's magnets carry no passkey; a tracker URL with a
# query string is dropped anyway), so the DB is world-readable.
# Slices: 1 crawl + search (this); 2 Haiku title normalisation + ids; 3 Torznab endpoint as an extra
# Prowlarr indexer next to the Cardigann one (a fallback for when the forum search misses).
{pkgs, ...}: let
  baravik-index =
    pkgs.writers.writePython3Bin "baravik-index" {
      libraries = [pkgs.python3Packages.beautifulsoup4];
      flakeIgnore = ["E501"];
    }
    (builtins.readFile ./baravik-index/baravik_index.py);
in {
  environment.systemPackages = [baravik-index];
  home-manager.users.eugene.home.file.".claude/skills/baravik-index/SKILL.md".source = ./baravik-index/SKILL.md;

  users.users.baravik-index = {
    isSystemUser = true;
    group = "baravik-index";
    description = "baravik-index crawler";
  };
  users.groups.baravik-index = {};

  systemd.services.baravik-index = {
    description = "baravik-index: crawl baravik.org listings and new/changed topics";
    after = ["network-online.target"];
    wants = ["network-online.target"];
    # a deploy must not restart (and wait for) a running crawl; the timer starts the next one with the new unit
    restartIfChanged = false;
    serviceConfig = {
      Type = "oneshot";
      User = "baravik-index";
      Group = "baravik-index";
      ExecStart = "${baravik-index}/bin/baravik-index crawl";
      # the first crawl reads ~2,100 topics at one request per 10 s
      TimeoutStartSec = "12h";
      StateDirectory = "baravik-index";
      StateDirectoryMode = "0755";
      UMask = "0022";
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      NoNewPrivileges = true;
      CapabilityBoundingSet = "";
      RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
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
      SystemCallArchitectures = "native";
      SystemCallFilter = ["@system-service" "~@privileged"];
      Nice = 10;
      IOSchedulingClass = "idle";
    };
  };

  systemd.timers.baravik-index = {
    wantedBy = ["timers.target"];
    timerConfig = {
      OnCalendar = "04:30";
      RandomizedDelaySec = "30min";
      Persistent = true;
    };
  };
}
