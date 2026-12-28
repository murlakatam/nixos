{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.mediabox.vaultBackup;

  # Why a script and not services.btrbk: the photos go from one btrfs disk to another with
  # rsync, and the 2TB also holds plain-dir service backups. A short script is easy to audit.
  # Directions: photos 8TB -> 2TB (snapshotted on both sides, so a deletion on the 8TB can be
  # recovered from the 2TB's history); service backups 2TB -> 8TB; archive 8TB -> 1TB and service
  # backups 2TB -> 1TB (a missing 1TB skips only its copies and fails the run). Movies/TV: no backup.
  vault-backup = pkgs.writeShellApplication {
    name = "vault-backup";
    runtimeInputs = with pkgs; [coreutils util-linux btrfs-progs rsync findutils gawk gnugrep];
    text = ''
      MAIN=/srv/main                     # 8TB top level (snapshots in $MAIN/.snapshots)
      BACKUP=/srv/backup                 # 2TB top level
      PHOTOS=/srv/photos                 # subvolume @photos on the 8TB
      PHOTO_MIRROR="$BACKUP/@photos"     # subvolume on the 2TB, created once by hand
      SVC_MIRROR="$MAIN/backup-mirror"   # copy of the service backups, on the 8TB
      ARCHIVE=/srv/archive               # subvolume @archive on the 8TB
      BACKUP2=/srv/backup2               # 1TB top level
      ARCHIVE_MIRROR="$BACKUP2/@archive" # subvolume on the 1TB, created once by hand
      SVC_MIRROR2="$BACKUP2/services"    # second copy of the service backups, on the 1TB
      SVC_DIRS=(nuc vaultwarden arr postgres)
      KEEP_DAILY=${toString cfg.keepDaily}
      KEEP_WEEKLY=${toString cfg.keepWeekly}
      DRY=0
      [ "''${1:-}" = "--dry-run" ] && DRY=1
      [ $# -le 1 ] || { echo "usage: vault-backup [--dry-run]" >&2; exit 2; }

      die() { echo "vault-backup: ERROR: $*" >&2; exit 1; }

      # Refuse to run unless both disks are really mounted btrfs (and are different
      # filesystems), so a missing disk never fills the other one or the root fs.
      for m in "$MAIN" "$BACKUP" "$PHOTOS" "$ARCHIVE"; do
        mountpoint -q "$m" || die "$m is not a mount point"
        [ "$(findmnt -no FSTYPE "$m")" = btrfs ] || die "$m is not btrfs"
      done
      [ "$(findmnt -no UUID "$MAIN")" != "$(findmnt -no UUID "$BACKUP")" ] \
        || die "$MAIN and $BACKUP are the same filesystem"
      btrfs subvolume show "$PHOTO_MIRROR" >/dev/null 2>&1 \
        || die "$PHOTO_MIRROR is not a subvolume (btrfs subvolume create $PHOTO_MIRROR)"
      # The 1TB is optional for the rest: without it, steps 1-2 still run and the run fails at the end.
      B2=0
      if mountpoint -q "$BACKUP2" && [ "$(findmnt -no FSTYPE "$BACKUP2")" = btrfs ] \
        && [ "$(findmnt -no UUID "$BACKUP2")" != "$(findmnt -no UUID "$MAIN")" ] \
        && btrfs subvolume show "$ARCHIVE_MIRROR" >/dev/null 2>&1; then
        B2=1
      else
        echo "vault-backup: ERROR: $BACKUP2 not mounted btrfs or $ARCHIVE_MIRROR missing; skipping the 1TB copies" >&2
      fi

      size() { du -sb --one-file-system "$1" 2>/dev/null | cut -f1; }

      # snapshot_of <dir>: if <dir> is a btrfs subvolume, take a read-only snapshot in
      # <fs>/.snapshots and print the path to read from; otherwise print <dir> itself.
      snapshot_of() {
        local dir=$1 fs=$2 name stamp snap
        if ! btrfs subvolume show "$dir" >/dev/null 2>&1; then echo "$dir"; return; fi
        name=$(basename "$dir"); stamp=$(date +%Y%m%d); snap="$fs/.snapshots/$name.$stamp"
        if [ "$DRY" = 1 ]; then echo "would snapshot $dir -> $snap" >&2; echo "$dir"; return; fi
        mkdir -p "$fs/.snapshots"
        [ -e "$snap" ] || btrfs subvolume snapshot -r "$dir" "$snap" >/dev/null
        echo "$snap"
      }

      # prune <fs> <name>: keep the newest KEEP_DAILY snapshots plus the newest KEEP_WEEKLY
      # Sunday snapshots; delete the rest.
      prune() {
        local fs=$1 name=$2 s d keep=() n=0 w=0
        mapfile -t all < <(find "$fs/.snapshots" -maxdepth 1 -name "$name.[0-9]*" 2>/dev/null | sort -r)
        for s in "''${all[@]}"; do
          d=''${s##*.}
          if [ $n -lt "$KEEP_DAILY" ]; then keep+=("$s"); n=$((n+1)); continue; fi
          if [ "$(date -d "$d" +%u)" = 7 ] && [ $w -lt "$KEEP_WEEKLY" ]; then keep+=("$s"); w=$((w+1)); fi
        done
        for s in "''${all[@]}"; do
          printf '%s\n' "''${keep[@]}" | grep -qxF "$s" && continue
          if [ "$DRY" = 1 ]; then echo "would delete old snapshot $s"; else btrfs subvolume delete "$s" >/dev/null; fi
        done
      }

      # mirror <src> <dst> <exclude...>: rsync one directory. Never creates <dst>'s parents
      # outside the (already verified) mounts; skips @media and anything under /srv/media.
      mirror() {
        local src=$1 dst=$2; shift 2
        [ -d "$src" ] || { echo "skip $src (missing)"; return; }
        local excl=(--exclude=/@media --exclude=/.snapshots --exclude=/lost+found)
        for e in "$@"; do excl+=("--exclude=$e"); done
        if [ "$DRY" = 1 ]; then
          local changes
          changes=$(rsync -aHAXn --delete -i "''${excl[@]}" "$src/" "$dst/" 2>/dev/null | wc -l || true)
          echo "would sync $src ($(size "$src") bytes) -> $dst ($changes changes)"
        else
          mkdir -p "$dst"
          rsync -aHAX --delete "''${excl[@]}" "$src/" "$dst/"
          echo "synced $src -> $dst"
        fi
      }

      # 1. photos 8TB -> 2TB from a read-only snapshot, then snapshot the copy on the 2TB.
      src=$(snapshot_of "$PHOTOS" "$MAIN")
      mirror "$src" "$PHOTO_MIRROR"
      prune "$MAIN" photos
      snapshot_of "$PHOTO_MIRROR" "$BACKUP" >/dev/null
      prune "$BACKUP" @photos

      # 2. service backups on the 2TB -> 8TB.
      for n in "''${SVC_DIRS[@]}"; do
        src=$(snapshot_of "$BACKUP/$n" "$BACKUP")
        mirror "$src" "$SVC_MIRROR/$n"
        [ "$B2" = 1 ] && mirror "$src" "$SVC_MIRROR2/$n"
        prune "$BACKUP" "$n"
      done

      # 2b. langrepack queue state (job files incl. the exceptions list; ~150K) 8TB -> 2TB and 1TB.
      # No --delete: a wiped or emptied queue can never wipe its backup (stale jobs are harmless).
      JOBS=/srv/media/Transmission/repack/jobs
      if [ ! -d "$JOBS" ]; then
        echo "skip $JOBS (missing)"
      elif [ "$DRY" = 1 ]; then
        echo "would copy $JOBS -> $BACKUP/langrepack-jobs"
      else
        dsts=("$BACKUP/langrepack-jobs")
        [ "$B2" = 1 ] && dsts+=("$SVC_MIRROR2/langrepack-jobs")
        for dst in "''${dsts[@]}"; do
          mkdir -p "$dst" # one command per line: set -e ignores a failure inside an && chain
          rsync -a --exclude='*.tmp' "$JOBS/" "$dst/" # .tmp: a save in progress, gone a moment later
          echo "copied $JOBS -> $dst"
        done
      fi

      # 3. archive 8TB -> 1TB, same pattern as the photos.
      if [ "$B2" = 1 ]; then
        src=$(snapshot_of "$ARCHIVE" "$MAIN")
        mirror "$src" "$ARCHIVE_MIRROR"
        prune "$MAIN" archive
        snapshot_of "$ARCHIVE_MIRROR" "$BACKUP2" >/dev/null
        prune "$BACKUP2" @archive
      fi

      [ "$B2" = 1 ] || die "the 1TB copies were skipped"
      [ "$DRY" = 1 ] && echo "dry run: nothing was changed" || echo "vault-backup: done"
    '';
  };
in {
  options.mediabox.vaultBackup = {
    enable = lib.mkEnableOption "photos 8TB -> 2TB, service backups 2TB -> 8TB and 1TB, archive 8TB -> 1TB, with snapshots";
    keepDaily = lib.mkOption {
      type = lib.types.int;
      default = 7;
    };
    keepWeekly = lib.mkOption {
      type = lib.types.int;
      default = 4;
    };
    startAt = lib.mkOption {
      type = lib.types.str;
      default = "*-*-* 03:30:00";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [vault-backup];

    systemd.services.vault-backup = {
      description = "Back up photos to the 2TB and service backups to the 8TB";
      startAt = cfg.startAt;
      unitConfig.OnFailure = "vault-backup-failed.service";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe vault-backup;
        Nice = 19;
        IOSchedulingClass = "idle";
      };
    };

    # Visible failure: a priority-err journal line (journalctl -p err -u vault-backup-failed).
    # A Telegram notice can hook in here later.
    systemd.services.vault-backup-failed = {
      description = "vault-backup failed";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.util-linux}/bin/logger -p user.err -t vault-backup 'VAULT BACKUP FAILED: see journalctl -u vault-backup'";
      };
    };
  };
}
