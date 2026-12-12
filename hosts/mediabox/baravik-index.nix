# baravik-index: a local catalogue of baravik.org release topics (titles, info hashes), because the forum's own
# search misses words. A daily timer crawls as its own static user into /var/lib/baravik-index/index.sqlite;
# agents (eugene) and langrepack read it with `baravik-index search`. Everything stored is public: titles,
# first posts, info hashes and public tracker URLs (baravik's magnets carry no passkey; a tracker URL with a
# query string is dropped anyway), so the DB is world-readable.
# Slices: 1 crawl + search; 2 Haiku title normalisation; 3 Torznab feed (baravik-index-torznab) as an extra
# Prowlarr indexer next to the Cardigann one (a fallback for when the forum search misses).
{
  config,
  inputs,
  lib,
  pkgs,
  ...
}: let
  claude = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.claude-code;
  baravik-index =
    pkgs.writers.writePython3Bin "baravik-index" {
      libraries = [pkgs.python3Packages.beautifulsoup4];
      flakeIgnore = ["E501"];
    }
    (builtins.readFile ./baravik-index/baravik_index.py);
  # Haiku naming runs only once the user has put a Claude Code OAuth token (`claude setup-token`) into sops.
  # sops keeps key names in plaintext, so this reads no secret.
  enrich = lib.hasInfix "\nbaravik-index-claude-token:" (builtins.readFile ../../secrets/mediabox.yaml);
  hardened = {
    Type = "oneshot";
    User = "baravik-index";
    Group = "baravik-index";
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
in {
  config = lib.mkMerge [
    {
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
        serviceConfig =
          hardened
          // {
            ExecStart = "${baravik-index}/bin/baravik-index crawl";
            # the first crawl reads ~2,100 topics at one request per 10 s
            TimeoutStartSec = "12h";
          };
      };

      # Torznab feed for Prowlarr (declarr.nix: indexer "Baravik index", baseUrl must match the port), next to the
      # Cardigann "Baravik" indexer: it finds what the forum's own search misses. Read-only on the world-readable DB.
      systemd.services.baravik-index-torznab = {
        description = "baravik-index Torznab feed for Prowlarr on 127.0.0.1:9698";
        wantedBy = ["multi-user.target"];
        before = ["prowlarr.service"];
        # (ProtectSystem=strict keeps /var/lib/baravik-index read-only; no StateDirectory, the crawler owns it)
        serviceConfig =
          removeAttrs hardened ["User" "Group" "StateDirectory" "StateDirectoryMode"]
          // {
            Type = "simple";
            ExecStart = "${baravik-index}/bin/baravik-index serve --port 9698";
            DynamicUser = true;
            Restart = "always";
            RestartSec = 5;
            IPAddressDeny = "any";
            IPAddressAllow = "localhost";
            Nice = 0;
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
    (lib.mkIf enrich {
      sops.secrets.baravik-index-claude-token = {};

      # Its own unit, pulled in by the crawl (Wants: runs whether the crawl succeeded or not) and ordered after
      # it: a Haiku failure never fails the crawl, and enrich itself exits 0 (un-named topics retry next run).
      systemd.services.baravik-index = {
        wants = ["baravik-index-enrich.service"];
        before = ["baravik-index-enrich.service"];
      };
      systemd.services.baravik-index-enrich = {
        description = "baravik-index: name new or retitled topics with Claude Haiku";
        restartIfChanged = false;
        environment = {
          BARAVIK_INDEX_CLAUDE = "${claude}/bin/claude";
          HOME = "/var/cache/baravik-index"; # claude keeps its config here
          DISABLE_AUTOUPDATER = "1";
          CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1";
        };
        serviceConfig =
          hardened
          // {
            # the token goes into claude's environment only, never onto a command line
            ExecStart = pkgs.writeShellScript "baravik-index-enrich" ''
              export CLAUDE_CODE_OAUTH_TOKEN
              CLAUDE_CODE_OAUTH_TOKEN=$(<"$CREDENTIALS_DIRECTORY/claude-token")
              exec ${baravik-index}/bin/baravik-index enrich
            '';
            LoadCredential = ["claude-token:${config.sops.secrets.baravik-index-claude-token.path}"];
            CacheDirectory = "baravik-index";
            TimeoutStartSec = "3h";
          };
      };
    })
  ];
}
