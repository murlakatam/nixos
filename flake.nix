{
  description = "My flake NixOs configuration";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
    home-manager = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # nix-index-database = {
    #   url = "github:nix-community/nix-index-database";
    #   inputs.nixpkgs.follows = "nixpkgs";
    # };
    nix-ld = {
      url = "github:Mic92/nix-ld";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Secrets management. See ./docs/secretsmgmt.md
    sops-nix = {
      url = "github:mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nix-flatpak = {
      url = "github:gmodena/nix-flatpak/?ref=latest";
    };
    ohMyOpencodeSrc = {
      url = "github:code-yeongyu/oh-my-opencode";
      flake = false;
    };
    llm-agents = {
      url = "github:numtide/llm-agents.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    asus-dialpad-driver = {
      url = "github:asus-linux-drivers/asus-dialpad-driver";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    nixos-facter-modules = {
      url = "github:nix-community/nixos-facter-modules";
    };
    # Private: herdr skill stack incl. a vendored herdr plugin.
    # Root can't fetch it, so nixos-rebuild-ai / `make system`
    # run `nix flake archive` as the user first to put it in the store.
    herdr-nix.url = "git+ssh://git@github.com/murlakatam/herdr-nix";
    # Declarative Radarr/Sonarr/Prowlarr config (fork of upidapi/declarr; adds --diff, bug fixes).
    declarr = {
      url = "github:murlakatam/declarr/7033b96befd4bb90566eab208c766e73ea6047be";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    obsidian-second-brain = {
      url = "github:eugeniughelbur/obsidian-second-brain/86f77d0115bf4a64d4e79ac5ec85bc9a2c03b8e4";
      flake = false;
    };
    obsidian-skills = {
      url = "github:kepano/obsidian-skills/1c3f6df5683588e39b12462a75d1d0fcf550f955";
      flake = false;
    };
    humanlayer-skills = {
      url = "github:humanlayer/skills/4d69d20f6e9b57b4fcf0d501ccfb1be961f0f329";
      flake = false;
    };
    # Belarusian Steam translation (Millennium plugin).
    steam-pa-belarusku = {
      url = "github:dzedahey/steam-pa-belarusku";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # belloc: launcher for Belarusian game translations (fork branch with the Nix flake).
    belloc = {
      url = "github:murlakatam/belloc/nix-flake";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # Hex voice dictation; compiles from source, so pinned (and its own nixpkgs kept) to avoid rebuilds.
    hex.url = "github:anomalyco/hex/v3.9.1";
    ponytail = {
      url = "github:DietrichGebert/ponytail/96608e078b2d5ea607c5c3b8b5a54d1c1fba6846";
      flake = false;
    };
  };
  outputs = {
    self,
    nixpkgs,
    home-manager,
    nix-ld,
    # nix-index-database,
    nix-flatpak,
    ...
  } @ inputs: let
    inherit (self) outputs;

    systems = [
      "x86_64-linux"
    ];
    host = "proartp16";
    username = "eugene";
    forAllSystems = nixpkgs.lib.genAttrs systems;

    # Import overlays explicitly
    overlays = import ./overlays {inherit inputs;};

    # Function to create globalEnvVars with the correct pkgs for NIX_LD
    mkGlobalEnvVars = pkgs: {
      NIX_LD_LIBRARY_PATH = "${pkgs.lib.makeLibraryPath [
        pkgs.stdenv.cc.cc
        pkgs.libunwind
        pkgs.libuuid
        pkgs.glibc
        pkgs.gmp
        pkgs.icu
        pkgs.openssl
        pkgs.zlib
        pkgs.curl
      ]}";
      NIX_LD = "${pkgs.stdenv.cc.libc_bin}/bin/ld.so";
    };
  in {
    packages = forAllSystems (system: import ./pkgs nixpkgs.legacyPackages.${system});

    checks = forAllSystems (system: {
      public-pool-regtest = nixpkgs.legacyPackages.${system}.callPackage ./pkgs/public-pool/regtest-check.nix {
        public-pool = self.packages.${system}.public-pool;
      };
      nuc-public-pool = nixpkgs.legacyPackages.${system}.callPackage ./hosts/nuc/public-pool-test.nix {};
    });

    formatter =
      forAllSystems (system: nixpkgs.legacyPackages.${system}.alejandra);

    overlays = overlays; # Export the overlays attribute set

    # Shared NixOS modules (options under dotfiles.*), importable by any host/flake.
    nixosModules = {
      tailscale = ./modules/shared/nixos/tailscale.nix;
      default = {imports = [./modules/shared/nixos/tailscale.nix];};
    };

    # Shared home-manager modules (options under dotfiles.*); see modules/shared/home/default.nix.
    homeManagerModules = import ./modules/shared/home {inherit inputs;};

    nixosConfigurations = let
      # Build a NixOS system for the given host name from a module list.
      mkHost = hostName: modules:
        nixpkgs.lib.nixosSystem {
          specialArgs = {
            inherit systems;
            inherit inputs;
            inherit username;
            host = hostName;
            inherit outputs;
          };
          modules = [self.nixosModules.default] ++ modules;
        };
    in {
      "${host}" = mkHost host [
        # Import global-env-vars.nix inside a module where pkgs is available
        ({pkgs, ...}: {
          _module.args.globalEnvVars = mkGlobalEnvVars pkgs;
        })
        nix-ld.nixosModules.nix-ld
        nix-flatpak.nixosModules.nix-flatpak
        inputs.steam-pa-belarusku.nixosModules.default
        inputs.belloc.nixosModules.default
        ./hosts/${host}/config.nix
        home-manager.nixosModules.home-manager
        # nix-index-database.nixosModules.nix-index
        {
          # Apply overlays to nixpkgs
          nixpkgs.overlays = builtins.attrValues outputs.overlays;

          home-manager.extraSpecialArgs = {
            inherit username;
            inherit inputs;
            inherit host;
            inherit systems;
            inherit outputs; # Ensure outputs is passed for overlays
          };
          home-manager.useUserPackages = true;
          home-manager.backupFileExtension = "backup";
          home-manager.users.${username} = {pkgs, ...}: {
            # Define globalEnvVars inside the Home Manager configuration
            _module.args.globalEnvVars = mkGlobalEnvVars pkgs;
            imports = [
              nix-flatpak.homeManagerModules.nix-flatpak
              ./hosts/${host}/home.nix
            ];
          };
          nixpkgs.config.allowUnfree = true;
          programs.nix-ld.dev.enable = true;
        }
      ];

      mediabox = mkHost "mediabox" [
        inputs.disko.nixosModules.disko
        inputs.nixos-facter-modules.nixosModules.facter
        inputs.sops-nix.nixosModules.sops
        {nixpkgs.config.allowUnfree = true;}
        ./hosts/mediabox/config.nix
      ];

      nuc = mkHost "nuc" [
        inputs.disko.nixosModules.disko
        inputs.nixos-facter-modules.nixosModules.facter
        inputs.sops-nix.nixosModules.sops
        {nixpkgs.config.allowUnfree = true;}
        ./hosts/nuc/config.nix
      ];
    };
  };
}
