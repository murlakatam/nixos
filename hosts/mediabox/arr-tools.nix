# arr-tools: rootless, allowlisted Radarr/Sonarr/Transmission/Plex/Prowlarr calls for agents running as eugene.
# The daemon (own DynamicUser) holds the keys; agents use the `arr-tools` CLI over a unix socket,
# gated by SO_PEERCRED uid. Design: ~/migration/docs/arr-tools-design.md (slice 1: read-only Radarr;
# slice 1b: read-only Transmission; slice 2: Radarr import/rescan, Transmission files, Plex scan;
# slice 3: Prowlarr search + donor torrents in Transmission/repack; slice 4: Sonarr).
# Audit log: journalctl -u arr-tools.
{
  config,
  lib,
  pkgs,
  ...
}: let
  # sops key -> credential name inside the unit
  credNames = {
    "arr-radarr-apikey" = "radarr-apikey";
    "arr-sonarr-apikey" = "sonarr-apikey";
    "transmission-username" = "transmission-username";
    "transmission-password" = "transmission-password";
    "plex-token" = "plex-token";
    "arr-prowlarr-apikey" = "prowlarr-apikey";
  };
  creds = builtins.attrNames credNames;
  arr-tools = pkgs.writers.writePython3Bin "arr-tools" {flakeIgnore = ["E501"];} (builtins.readFile ./arr-tools/arr_tools.py);
in {
  environment.systemPackages = [arr-tools];

  # Declared by declarr.nix (and telegram-requests.nix) too; this only adds the restart.
  sops.secrets = lib.genAttrs creds (_: {restartUnits = ["arr-tools.service"];});

  systemd.services.arr-tools = {
    description = "arr-tools: allowlisted Radarr/Sonarr/Transmission/Plex/Prowlarr calls over /run/arr-tools/sock";
    wantedBy = ["multi-user.target"];
    after = ["radarr.service" "sonarr.service" "transmission.service" "plex.service" "prowlarr.service"];
    environment = {
      ARR_TOOLS_USERS = "eugene langrepack"; # langrepack: the repack worker (langrepack.nix), only USER_OPS
      RADARR_URL = "http://127.0.0.1:${toString config.services.radarr.settings.server.port}";
      SONARR_URL = "http://127.0.0.1:${toString config.services.sonarr.settings.server.port}";
      TRANSMISSION_URL = "http://127.0.0.1:${toString config.services.transmission.settings.rpc-port}/transmission/rpc";
      PLEX_URL = "http://127.0.0.1:32400";
      PROWLARR_URL = "http://127.0.0.1:${toString config.services.prowlarr.settings.server.port}";
      # Radarr sees the library as /srv/media/Media, Plex's libraries as the bind mount (plex.nix).
      PLEX_PATH_ALIASES = "/srv/media/Media=/mnt/MediaLibrary1TB/Media";
    };
    serviceConfig = {
      ExecStart = "${arr-tools}/bin/arr-tools serve";
      DynamicUser = true;
      LoadCredential = lib.mapAttrsToList (k: n: "${n}:${config.sops.secrets.${k}.path}") credNames;
      RuntimeDirectory = "arr-tools";
      RuntimeDirectoryMode = "0755";
      Restart = "on-failure";
      # library.swap: write Media/ and repack/ as group media (dirs are root:media 2775).
      # One RW mount for both: each ReadWritePaths entry is its own bind mount, and link()/rename()
      # across mounts fail with EXDEV even on one filesystem. complete/ (also media-writable) stays
      # RO; the rest of /srv/media isn't writable by group media. The code's root checks narrow further.
      SupplementaryGroups = ["media"];
      ReadWritePaths = ["/srv/media"];
      ReadOnlyPaths = ["/srv/media/Transmission/complete"];
      UMask = "0002";
      # Hardening: talks to localhost only, sees no homes, no privileges.
      IPAddressDeny = "any";
      IPAddressAllow = "localhost";
      RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      NoNewPrivileges = true;
      CapabilityBoundingSet = "";
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectControlGroups = true;
      LockPersonality = true;
      RestrictNamespaces = true;
      SystemCallFilter = ["@system-service"];
    };
  };

  # Radarr never imports a grab whose file name it can't parse ("unfaithful.mkv"); this does, for the movie
  # it grabbed it for. Daytime only: imports make Plex scan, and someone sleeps next to the box.
  systemd.services.radarr-import-stuck = {
    description = "Import finished Radarr grabs with unparseable file names";
    after = ["arr-tools.service"];
    serviceConfig = {
      Type = "oneshot";
      User = "eugene"; # on ARR_TOOLS_USERS
      ExecStart = "${arr-tools}/bin/arr-tools radarr.import-stuck";
    };
  };
  systemd.timers.radarr-import-stuck = {
    wantedBy = ["timers.target"];
    timerConfig.OnCalendar = "*-*-* 09..20:00/10";
  };

  # Skill for agents on this box (ops, examples, what is refused).
  home-manager.users.eugene.home.file.".claude/skills/arr-tools/SKILL.md".source = ./arr-tools/SKILL.md;
}
