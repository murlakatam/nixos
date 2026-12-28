# langrepack: add Russian/English audio from a donor release to a Belarusian (baravik) base, in sync.
# CLI: probe, merge, search, enqueue, enqueue-series, map, recheck-bel, alt, status, step, work, choose, bel-donor, drop-season, exempt, unexempt, nudge, investigating, requeue, remerge, priority, tick, override. Slice 4c: a timer runs `tick`
# as its own static user (it parses untrusted torrent media unattended, so no access to eugene's home).
# Design: ~/migration/docs/lang-repack-design.md. Tracker: ~/migration/docs/langrepack-TODO.md.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.services.langrepack;
  ffmpeg = pkgs.ffmpeg-headless;
  src =
    builtins.replaceStrings
    [''"LANGREPACK_FFMPEG", "ffmpeg"'' ''"LANGREPACK_FFPROBE", "ffprobe"'' ''"LANGREPACK_MKVMERGE", "mkvmerge"'']
    [
      ''"LANGREPACK_FFMPEG", "${ffmpeg}/bin/ffmpeg"''
      ''"LANGREPACK_FFPROBE", "${ffmpeg}/bin/ffprobe"''
      ''"LANGREPACK_MKVMERGE", "${pkgs.mkvtoolnix-cli}/bin/mkvmerge"''
    ]
    (builtins.readFile ./langrepack/langrepack.py);
  langrepack =
    pkgs.writers.writePython3Bin "langrepack" {
      libraries = [pkgs.python3Packages.numpy];
      flakeIgnore = ["E501"];
    }
    src;
  repack = "/srv/media/Transmission/repack";
  # the tick and the weekly re-check share one sandbox: they parse untrusted media / talk to arr-tools only
  hardened = {
    Type = "oneshot";
    User = "langrepack";
    Group = "media";
    UMask = "0002";
    # Library writes go through arr-tools (library.swap); these units only write repack/.
    ProtectSystem = "strict";
    ReadWritePaths = [repack];
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    # No network: the only peer is arr-tools over its unix socket (a filesystem path, so it still works).
    PrivateNetwork = true;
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
    SystemCallArchitectures = "native";
    SystemCallFilter = ["@system-service" "~@privileged"];
    # Quiet neighbour: at most 4 of 12 cores, idle IO.
    CPUQuota = "400%";
    Nice = 10;
    IOSchedulingClass = "idle";
  };
in {
  options.services.langrepack.window = lib.mkOption {
    type = lib.types.enum ["daytime" "always"];
    default = "daytime";
    description = "When the worker may run CPU work (merge, retag): daytime = 09:00-20:00 local (bedroom rule), or always.";
  };

  config = {
    # ffmpeg and mkvtoolnix: for agents that look into a job's files
    environment.systemPackages = [langrepack ffmpeg pkgs.mkvtoolnix-cli];
    home-manager.users.eugene.home.file.".claude/skills/langrepack/SKILL.md".source = ./langrepack/SKILL.md;

    users.users.langrepack = {
      isSystemUser = true;
      group = "media";
      description = "langrepack worker";
    };

    # repack/out is made by the tool itself (eugene created it 775 by hand).
    # jobs/ is not for group media: text in a job file reaches agents that run as eugene (investigate.sh), so only
    # eugene (owner) and the two langrepack users write there. Files get group users (setgid), which is eugene's.
    # logs/ the same (investigation agents read it), but only langrepack and eugene write merge logs.
    # ACLs, not a new group: they also hold for a tick that is running during the deploy.
    systemd.tmpfiles.rules =
      lib.concatMap (d: [
        "d ${d} 2775 eugene users -"
        "a+ ${d} - - - - u:langrepack:rwx,u:langrepack-web:rwx"
      ]) ["${repack}/jobs" "${repack}/jobs/donors" "${repack}/jobs/bases" "${repack}/jobs/retired"]
      ++ [
        "Z ${repack}/jobs - - users -"
        "d ${repack}/logs 2775 eugene users -"
        "a+ ${repack}/logs - - - - u:langrepack:rwx"
        "Z ${repack}/logs - - users -"
      ];

    systemd.services.langrepack = {
      description = "langrepack tick: fetch donor audio, merge in the window, swap via arr-tools";
      after = ["arr-tools.service"];
      environment.LANGREPACK_ARR_TOOLS = "/run/current-system/sw/bin/arr-tools";
      # a deploy must not restart a running tick and then wait for it (a 20-min tick held 3ded159's activation);
      # the timer starts the next tick with the new unit anyway
      restartIfChanged = false;
      serviceConfig =
        hardened
        // {
          ExecStart = "${langrepack}/bin/langrepack tick --window ${cfg.window}";
          TimeoutStartSec = "6h";
        };
    };

    # weekly baravik search for rus_only titles (slice 5d): ~40 slow searches, network only, any hour
    systemd.services.langrepack-recheck = {
      description = "langrepack recheck-bel: weekly baravik search for rus_only films and seasons";
      after = ["arr-tools.service"];
      environment.LANGREPACK_ARR_TOOLS = "/run/current-system/sw/bin/arr-tools";
      restartIfChanged = false;
      serviceConfig =
        hardened
        // {
          ExecStart = "${langrepack}/bin/langrepack recheck-bel";
          TimeoutStartSec = "3h";
        };
    };

    systemd.timers.langrepack = {
      wantedBy = ["timers.target"];
      timerConfig = {
        # first run 5 min after the timer starts: never inside a deploy's activation (a failed tick would roll it back)
        OnActiveSec = "5min";
        OnUnitInactiveSec = "15min";
      };
    };

    systemd.timers.langrepack-recheck = {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnCalendar = "Sun 10:00";
        Persistent = true;
      };
    };
  };
}
