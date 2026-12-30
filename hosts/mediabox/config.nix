{
  config,
  pkgs,
  inputs,
  ...
}: {
  imports = [
    ./disko.nix
    ./users.nix
    ./secrets.nix
    ./plex.nix
    ./transmission.nix
    ./cloudflared.nix
    ./vaultwarden.nix
    ./arr.nix
    ./tor.nix
    ./prowlarr.nix
    ./declarr.nix
    ./arr-tools.nix
    ./deploy.nix
    ./deploy-bot.nix
    ./langrepack.nix
    ./langrepack-web.nix
    ./langrepack-investigate.nix
    ./ai-ask.nix
    ./artifactory.nix
    ./trip-planner.nix
    ./anibel.nix
    ./baravik-index.nix
    ./telegram-requests.nix
    ./herdr.nix
    ./postgres.nix
    ./samba.nix
    ./vault-backup.nix
    ./photos.nix
  ];

  # declarr: sync (WRITES) after a verified-zero --diff; backups in /srv/backup/arr/2026-11-15, restore: docs/arr-restore.md.
  mediabox.declarr.enable = true;
  mediabox.declarr.sync = true;

  # baravik.org (Belarusian) indexer, guest search, preferred over RuTracker (prowlarr.nix, declarr.nix).
  # Logged in with sops baravik-username / baravik-password (guest search also works).
  mediabox.baravik.enable = true;
  mediabox.baravik.login = true;

  # Telegram request bot (Searcharr). IDs are not secret. Add Olga's ID here when known.
  local.searcharr = {
    enable = true;
    belarusianTitles.enable = true;
    allowedUserIds = [
      680033455 # Eugene
      657340029 # Olga
      9180939600 # family
    ];
    # "Available in Plex" messages to the family group. If the log says "chat not found",
    # use -1005135740760 (supergroup form of the same id).
    notify = {
      enable = true;
      chatId = -5135740760;
      failures.enable = true; # nothing found / download failed / import stuck
    };
    status.enable = true; # /status: requests with live download state
    commandMenu.enable = true; # Telegram "/" menu (/users only in admins' private chats)
    # Users from Nix, requests from the arr searcharr-<id> tags. Rollback: declarative.enable = false.
    declarative.enable = true;
    users = {
      "680033455" = {
        username = "girl_has_n0_name";
        admin = true;
      };
      "657340029".username = "olgabrnvsk";
      "9180939600" = {};
    };
  };

  # Tailnet: reach Plex/SSH over tailscale0 without opening them on LAN/WAN.
  dotfiles.tailscale = {
    enable = true;
    trustTailnet = true;
  };

  networking.hostName = "mediabox";
  system.stateVersion = "26.05";

  # Boot
  boot.loader.systemd-boot.enable = true;
  boot.loader.systemd-boot.memtest86.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;
  hardware.facter.reportPath = ./facter.json;

  # Nix
  nix.settings = {
    experimental-features = ["nix-command" "flakes"];
    # eugene is not trusted: that is root through the nix daemon, from inside any agent sandbox.
    trusted-users = ["root"];
    # proartp16's signing key, for `nix copy` from the laptop.
    trusted-public-keys = ["proartp16-1:zopHcqQuoB3NC5VnRaP56d1uYc73qmUsHt01/EWxOLM="];
  };
  nixpkgs.config.allowUnfree = true;

  # /srv/backup must stay traversable (0755): service users (vaultwarden, ...) write their own
  # 07x0 subdirs. A hand-made `install -d -m 0700` once broke the vaultwarden backup.
  systemd.tmpfiles.rules = [
    "z /srv/backup 0755 root root -"
    "d /srv/backup/arr 0700 root root -"
  ];

  # Photos 8TB -> 2TB @photos and service backups 2TB -> 8TB, nightly (vault-backup.nix).
  mediabox.vaultBackup.enable = true;

  zramSwap.enable = true;
  services.fstrim.enable = true;
  time.timeZone = "Australia/Sydney";

  # Firewall: SSH only
  networking.firewall = {
    enable = true;
    allowedTCPPorts = [22];
  };

  # mediabox.local
  services.avahi = {
    enable = true;
    nssmdns4 = true;
    settings.publish = {
      "disable-publishing" = false;
      publish-addresses = true;
    };
  };

  # Never sleep
  systemd.targets = {
    sleep.enable = false;
    suspend.enable = false;
    hibernate.enable = false;
    hybrid-sleep.enable = false;
  };
  services.logind.settings.Login = {
    HandlePowerKey = "ignore";
    HandleSuspendKey = "ignore";
    HandleHibernateKey = "ignore";
    HandleLidSwitch = "ignore";
    IdleAction = "ignore";
  };

  # SSH
  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "no";
    };
  };

  environment.systemPackages = with pkgs; [
    inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.herdr
    git
    htop
    btop
    smartmontools
    nvme-cli
    lm_sensors
    pciutils
    usbutils
    rsync
    tmux
    jq
  ];

  # Graphics: Intel UHD 630 (Quick Sync) + NVIDIA GTX 1060 (Pascal)
  hardware.graphics = {
    enable = true;
    extraPackages = with pkgs; [
      intel-media-driver
      vpl-gpu-rt
    ];
  };
  services.xserver.videoDrivers = ["nvidia"];
  hardware.nvidia = {
    open = false;
    # Pascal is only supported up to the 580 branch.
    package = config.boot.kernelPackages.nvidiaPackages.legacy_580;
    nvidiaPersistenced = true;
  };

  # Fixed NIC names by permanent MAC: PCI-path names (enp3s0/wlp2s0) shifted when a PCIe SATA
  # card was added, and the NM profiles and firewall rules stopped matching (box left offline).
  systemd.network.links = {
    "10-lan0" = {
      matchConfig.PermanentMACAddress = "10:e7:c6:15:33:68";
      linkConfig.Name = "lan0";
    };
    "10-wifi0" = {
      matchConfig.PermanentMACAddress = "fc:01:7c:32:1c:7d";
      linkConfig.Name = "wifi0";
    };
  };

  # Networking: Wi-Fi (wifi0) via NetworkManager profile, ethernet (lan0) via DHCP
  networking.networkmanager = {
    enable = true;
    wifi.powersave = false;
    ensureProfiles = {
      environmentFiles = [config.sops.secrets."wifi-env".path];
      # Primary link: ethernet. Wi-Fi is a manual fallback (`nmcli con up wifi`).
      profiles.ethernet = {
        connection = {
          id = "ethernet";
          type = "ethernet";
          interface-name = "lan0";
          autoconnect = true;
        };
        ipv4.method = "auto";
        ipv6.method = "auto";
      };
      profiles.wifi = {
        connection = {
          id = "wifi";
          type = "wifi";
          interface-name = "wifi0";
          autoconnect = false;
        };
        wifi = {
          mode = "infrastructure";
          ssid = "$WIFI_SSID";
        };
        wifi-security = {
          key-mgmt = "wpa-psk";
          psk = "$WIFI_PSK";
        };
        ipv4.method = "auto";
        ipv6.method = "auto";
      };
    };
  };
}
