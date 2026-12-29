{
  disko.devices.disk = {
    system = {
      type = "disk";
      device = "/dev/disk/by-id/nvme-SAMSUNG_MZVLW256HEHP-000H1_S340NA0K727234";
      content = {
        type = "gpt";
        partitions = {
          ESP = {
            size = "1G";
            type = "EF00";
            content = {
              type = "filesystem";
              format = "vfat";
              mountpoint = "/boot";
              mountOptions = ["umask=0077"];
            };
          };
          root = {
            size = "100%";
            content = {
              type = "btrfs";
              extraArgs = ["-f"];
              subvolumes = let
                opts = ["compress=zstd" "noatime"];
              in {
                "@root" = {
                  mountpoint = "/";
                  mountOptions = opts;
                };
                "@nix" = {
                  mountpoint = "/nix";
                  mountOptions = opts;
                };
                "@home" = {
                  mountpoint = "/home";
                  mountOptions = opts;
                };
                "@log" = {
                  mountpoint = "/var/log";
                  mountOptions = opts;
                };
                "@lib" = {
                  mountpoint = "/var/lib";
                  mountOptions = opts;
                };
              };
            };
          };
        };
      };
    };

    # Seagate 2TB: SMART PASSED, no growth in 5/187/197/198 since the first survey.
    # History of 39,620 UDMA CRC errors and 61 old uncorrectables; SATA cable replaced
    # 2026-11-11. Fine as a backup target, not as the only copy of anything.
    backup = {
      type = "disk";
      device = "/dev/disk/by-id/ata-ST2000DM006-2DM164_Z4ZC5XYZ";
      content = {
        type = "gpt";
        partitions.backup = {
          size = "100%";
          content = {
            type = "btrfs";
            extraArgs = ["-f"];
            mountpoint = "/srv/backup";
            mountOptions = ["compress=zstd" "noatime" "nofail"];
          };
        };
      };
    };

    # WD Blue 1TB (ex "Archive" USB disk, now internal): second backup disk. Holds @archive
    # (copy of /srv/archive) and services/ (copy of the service backups). vault-backup.nix.
    # Partitioned and formatted by hand 2026-12-06 (partlabel and label as disko would).
    backup2 = {
      type = "disk";
      device = "/dev/disk/by-id/ata-WDC_WD10JPVT-75A1YT0_WX21E42AYS02";
      content = {
        type = "gpt";
        partitions.backup2 = {
          size = "100%";
          content = {
            type = "btrfs";
            extraArgs = ["-f" "-L" "backup2"];
            mountpoint = "/srv/backup2";
            mountOptions = ["compress=zstd" "noatime" "nofail"];
          };
        };
      };
    };

    # Seagate 2TB in a USB enclosure (bought used): spare backup volume, no jobs write to it yet.
    # SMART long test clean 2026-12-15, but 1,801 old uncorrectable errors and it ran at 59 C under
    # load in its old enclosure. Not for the only copy of anything.
    # Partitioned and formatted by hand (partlabel and label as disko would).
    backup3 = {
      type = "disk";
      device = "/dev/disk/by-id/ata-ST2000DM001-9YN164_Z1E01QY1";
      content = {
        type = "gpt";
        partitions.backup3 = {
          size = "100%";
          content = {
            type = "btrfs";
            extraArgs = ["-f" "-L" "backup3"];
            mountpoint = "/srv/backup3";
            mountOptions = ["compress=zstd" "noatime" "nofail"];
          };
        };
      };
    };

    # WD Red Plus 8TB: main drive (media + photos, docs/8tb-layout.md). Top level at /srv/main
    # (snapshots live in /srv/main/.snapshots). @media = library + Transmission together:
    # hardlinks need ONE subvolume. @photos = photos and home videos in one tree. Movies/TV have
    # no backup by choice; photos are backed up to the 2TB (vault-backup.nix).
    main = {
      type = "disk";
      device = "/dev/disk/by-id/ata-WDC_WD80EFPX-68C4ZN0_WD-1F1KD0RU";
      content = {
        type = "gpt";
        partitions.main = {
          size = "100%";
          content = {
            type = "btrfs";
            extraArgs = ["-f" "-L" "main"];
            mountpoint = "/srv/main";
            mountOptions = ["compress=zstd:1" "noatime" "nofail"];
            # Same paths the services used before, so plex/transmission/arr/samba don't change.
            subvolumes = let
              opts = ["compress=zstd:1" "noatime" "nofail"];
            in {
              "@media" = {
                mountpoint = "/srv/media";
                mountOptions = opts;
              };
              "@photos" = {
                mountpoint = "/srv/photos";
                mountOptions = opts;
              };
              # Old PC/laptop files from the WD Archive 1TB (code, documents, family folders).
              "@archive" = {
                mountpoint = "/srv/archive";
                mountOptions = opts;
              };
            };
          };
        };
      };
    };
  };
}
