# anibel: Belarusian dubs/subs from anibel.net (anime + cinema) for agents on this box.
# Step 1: read-only `anibel search` / `anibel show` (public GraphQL + player API, no login).
# Step 2: `anibel fetch` (as eugene) only queues a request in repack/anibel/queue/. anibel-fetch.path starts
# anibel-fetch.service as its own static user `anibel` (group media): it downloads and remuxes (ffmpeg -c copy)
# into repack/anibel/<slug>/. It parses untrusted media, so: network, but no home, no write outside its staging.
# Step 3: `anibel add` (as eugene): fetch, then import via arr-tools (never over a library file), Plex scan, langrepack enqueue.
# anibel-newznab.service: a read-only Newznab feed on 127.0.0.1:9697, the "anibel" indexer in Prowlarr (declarr.nix).
# anibel-index.timer: hourly crawl of the catalogue into a local SQLite index the feed searches.
{pkgs, ...}: let
  ffmpeg = pkgs.ffmpeg-headless;
  src =
    builtins.replaceStrings
    [''"ANIBEL_FFMPEG", "ffmpeg"'' ''"ANIBEL_FFPROBE", "ffprobe"'']
    [''"ANIBEL_FFMPEG", "${ffmpeg}/bin/ffmpeg"'' ''"ANIBEL_FFPROBE", "${ffmpeg}/bin/ffprobe"'']
    (builtins.readFile ./anibel/anibel.py);
  anibel = pkgs.writers.writePython3Bin "anibel" {flakeIgnore = ["E501"];} src;
  # Made by `anibel fetch` (as eugene, owner of repack/) on first use, 2775 group media. No tmpfiles rule:
  # tmpfiles refuses paths under Transmission/ -> repack/ (owner eugene) as an unsafe transition (see langrepack.nix).
  staging = "/srv/media/Transmission/repack/anibel";
in {
  environment.systemPackages = [anibel];
  home-manager.users.eugene.home.file.".claude/skills/anibel/SKILL.md".source = ./anibel/SKILL.md;

  users.users.anibel = {
    isSystemUser = true;
    group = "media";
    description = "anibel fetch worker";
  };

  # A request file in the queue starts the worker; it takes every request out of the queue (done or failed),
  # so the path unit can't loop.
  systemd.paths.anibel-fetch = {
    description = "anibel fetch queue: start anibel-fetch.service when a request is queued";
    wantedBy = ["paths.target"];
    # Also: a Sonarr or Radarr grab (.nzb in its Usenet Blackhole folder, see `blackhole` in anibel.py).
    pathConfig.PathExistsGlob = ["${staging}/queue/*.json" "${staging}/blackhole/nzb/*.nzb" "${staging}/blackhole/radarr/nzb/*.nzb"];
  };

  systemd.services.anibel-fetch = {
    description = "anibel fetch: download + remux queued anibel.net titles into ${staging}";
    # Also run once per boot/switch: with an empty queue it exits 0 at once, which clears a failed state
    # (a failed unit makes every switch report status 4) and picks up anything left in the queue.
    wantedBy = ["multi-user.target"];
    # Not oneshot: a oneshot's start lasts until it exits, and multi-user.target (so every deploy) waited for
    # a whole download. A deploy restarts it on the new code; `work` puts the interrupted request back in
    # the queue first and it resumes from .work/.
    serviceConfig = {
      Type = "exec";
      ExecStart = "${anibel}/bin/anibel work";
      User = "anibel";
      Group = "media";
      UMask = "0002";
      ProtectSystem = "strict";
      ReadWritePaths = ["-${staging}"];
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      # Network: anibel.net, *.anibel.stream, Google Drive. AF_UNIX for nscd (DNS).
      RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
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
      SystemCallArchitectures = "native";
      SystemCallFilter = ["@system-service" "~@privileged"];
      # Downloads + stream copy only; keep it a quiet neighbour anyway.
      CPUQuota = "200%";
      Nice = 10;
      IOSchedulingClass = "idle";
    };
  };

  # Local index: the whole catalogue (a few GraphQL pages) into /var/lib/anibel-index/index.sqlite, hourly.
  # anibel-newznab searches it and lists what got dubbed since (RSS); `anibel search --local` reads it too.
  # Public catalogue data only, so the DB is world-readable (anibel-newznab is a DynamicUser).
  systemd.services.anibel-index = {
    description = "anibel index: crawl anibel.net's catalogue into /var/lib/anibel-index";
    after = ["network-online.target"];
    wants = ["network-online.target"];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${anibel}/bin/anibel index";
      User = "anibel";
      Group = "media";
      StateDirectory = "anibel-index";
      StateDirectoryMode = "0755";
      UMask = "0022";
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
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
      LockPersonality = true;
      SystemCallArchitectures = "native";
      SystemCallFilter = ["@system-service" "~@privileged"];
    };
  };
  systemd.timers.anibel-index = {
    wantedBy = ["timers.target"];
    timerConfig = {
      OnBootSec = "2min"; # also right after the deploy that adds it: the feed asks anibel live until then
      OnUnitActiveSec = "1h";
      RandomizedDelaySec = "5min";
    };
  };

  # Newznab feed for Prowlarr (declarr.nix: indexer "anibel", baseUrl must match the port). Read-only:
  # catalogue + player API lookups, ffprobe of a Drive file's header (its resolution), no files written.
  systemd.services.anibel-newznab = {
    description = "anibel Newznab feed for Prowlarr on 127.0.0.1:9697";
    wantedBy = ["multi-user.target"];
    before = ["prowlarr.service"];
    after = ["network-online.target"];
    wants = ["network-online.target"];
    serviceConfig = {
      ExecStart = "${anibel}/bin/anibel serve-newznab --port 9697";
      DynamicUser = true;
      Restart = "always";
      RestartSec = 5;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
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
      LockPersonality = true;
      SystemCallArchitectures = "native";
      SystemCallFilter = ["@system-service" "~@privileged"];
      MemoryMax = "256M";
    };
  };
}
