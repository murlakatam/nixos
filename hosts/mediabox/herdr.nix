# herdr-core on mediabox (herdr-nix core flavour, see the herdr-nix-core skill):
# terminals that survive SSH logout and reboots, attach with `hc` over SSH or
# from the laptop's Herdr app. Home-manager exists here only for this.
{
  inputs,
  outputs,
  pkgs,
  ...
}: let
  # tuicr-wrapper's "new terminal window" for sessions here: Claude runs in an hc terminal with no
  # TUI, tmux or local app, so tuicr runs in its own hc terminal and the laptop's Herdr app shows it
  # as a popup. Blocks until tuicr exits, as the wrapper expects.
  tuicrTerminalRun = pkgs.writeShellScript "tuicr-hc-popup" ''
    t=$(hc run --bg --no-notify --json "$@" | ${pkgs.jq}/bin/jq -r '.address // empty')
    [ -n "$t" ] || { echo "[tuicr] could not start tuicr in herdr-core" >&2; exit 1; }
    # The app learns of the terminal a moment after hc run returns.
    shown=
    for _ in $(seq 10); do
      hc exec --on proartp16 -- herdr-app do terminal.peek --terminal "mediabox/$t" >/dev/null 2>&1 && { shown=1; break; }
      sleep 0.5
    done
    [ -n "$shown" ] || echo "[tuicr] no Herdr app popup (laptop off?): open it with 'hc attach $t' here, or peek mediabox/$t in the app" >&2
    while [ "$(hc get "$t" 2>/dev/null | ${pkgs.jq}/bin/jq -r '.state // "gone"')" = live ]; do sleep 0.5; done
    hc rm "$t" >/dev/null 2>&1 || true
  '';
  # The only way back to the laptop: one line to a live agent terminal there, through its
  # report broker (modules/homeManagerModules/opencode-report.sh). No shell, no SSH.
  # `report --host` names the machine it reaches (herdr-nix's herd-route asks).
  report = pkgs.writeShellScriptBin "report" ''
    [ "''${1-}" != --host ] || { echo proartp16; exit 0; }
    [ $# -ge 2 ] || { echo "usage: report <laptop terminal> <text>" >&2; exit 2; }
    target=''${1#proartp16/}
    shift
    out=$(printf '%s\n%s' "$target" "$*" |
      ${pkgs.coreutils}/bin/head -c 4000 |
      ${pkgs.socat}/bin/socat -t 60 - TCP4:proartp16.tail328048.ts.net:7717,connect-timeout=10)
    echo "$out"
    [ "$out" = sent ]
  '';
in {
  imports = [
    inputs.home-manager.nixosModules.home-manager
    ../../modules/shared/nixos/opencode-policy.nix
  ];

  # herdr-core keeps running with nobody logged in.
  users.users.eugene.linger = true;

  # Laptop host key for Tailscale SSH (herd-evacuate delegates to it). Public key,
  # as presented by the laptop; replaces a hand-added known_hosts entry.
  programs.ssh.knownHosts."proartp16.tail328048.ts.net".publicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOX/nQ/S5JN3r2vsKTtBcBXfm3djn6PdewgXAcQ8V3Wy";

  home-manager = {
    useGlobalPkgs = true;
    useUserPackages = true;
    backupFileExtension = "backup";
    extraSpecialArgs = {inherit inputs;};
    users.eugene = {
      imports = [
        inputs.herdr-nix.homeManagerModules.nocompat
        outputs.homeManagerModules.knowledge-base
        outputs.homeManagerModules.ai-permissions
        outputs.homeManagerModules.claude-code
        outputs.homeManagerModules.skills
        outputs.homeManagerModules.obsidian-second-brain
        outputs.homeManagerModules.oh-my-claudecode
        outputs.homeManagerModules.claude-plugins
        # opencode with the resume patch and Claude's secret denies, as on proartp16.
        # Login is manual, once: `opencode`, then /connect > Claude Agent.
        ../../modules/homeManagerModules/opencode.nix
      ];
      # Secrets unreadable to opencode agents; they push with these keys through an agent.
      dotfiles.opencode-sandbox = {
        enable = true;
        deployKeys = ["id_ed25519_github_nixos" "id_ed25519_github_brain" "id_ed25519_github_herdr_nix"];
      };
      dotfiles.oh-my-claudecode = {
        enable = true;
        package = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.oh-my-claudecode;
      };
      # As on proartp16, minus show-me (opens pages in a desktop browser). LSP: only
      # pylsp and nixd are installed (Python tools, Nix config); TS/C# entries stay idle.
      dotfiles.claude-plugins = {
        enable = true;
        obsidianSkills.src = inputs.obsidian-skills;
        ponytail.src = inputs.ponytail;
        lsp.enable = true;
      };
      # ai.permissions.* (herdr hooks + allow list) merged into ~/.claude/settings.json.
      dotfiles.ai-permissions.enable = true;
      # Shared Claude Code setup; headless, so no notifications.
      dotfiles.claude-code = {
        enable = true;
        modelLabel.enable = true;
        statusLine = {
          enable = true;
          package = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.ccstatusline;
        };
      };
      home.stateVersion = "26.05";
      # Resume runs from zsh's initContent, so HM must own ~/.zshrc.
      programs.zsh.enable = true;
      herdr-nix.core.enable = true;
      # No Herdr app here: herd-evacuate runs on the laptop over Tailscale SSH.
      herdr-nix.evacuate.appHost = "proartp16.tail328048.ts.net";
      # FQDN: the short name fails host key checking (knownHosts above).
      herdr-nix.hcMachines.proartp16 = "proartp16.tail328048.ts.net";
      # Claude Code for sessions moved here (herd-evacuate) and for resume after
      # reboot. Login is manual, once: `ssh mediabox`, then `claude /login`.
      # Brain vault as local files for agent sessions here (headless: no Obsidian). Synced
      # hourly through the github-brain deploy key alias (users.nix).
      dotfiles.knowledge-base = {
        enable = true;
        obsidian.enable = false;
        vaults.brain = {
          path = "/home/eugene/docs/brain";
          remote = "git@github-brain:murlakatam/brain.git";
        };
      };
      # Shared generic skills. in-browser needs a desktop Chrome. build-a-demo and kungfu stay
      # off (no package given).
      dotfiles.skills = {
        enable = true;
        exclude = ["in-browser"];
        extraSections.tuicr-review = ''
          ## Host: mediabox

          `tuicr-wrapper` runs tuicr in its own hc terminal and asks the laptop's Herdr app
          (`hc exec --on proartp16`) to show it as a popup. If the laptop is off it prints the
          terminal's address instead: the user opens it with `hc attach <t>` over SSH, and the
          wrapper keeps blocking until tuicr exits.
        '';
      };
      herdr-nix.tuicr = {
        enable = true;
        terminalRun = "${tuicrTerminalRun}";
      };
      # The vault skills' obsidian-ingest command, plus their "Vault path" sections.
      dotfiles.obsidian-second-brain = {
        enable = true;
        src = inputs.obsidian-second-brain;
        vaultPath = "/home/eugene/docs/brain";
      };
      home.packages = [
        report
        inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.claude-code
        # Claude LSP servers (claude-plugins above)
        pkgs.python3Packages.python-lsp-server
        pkgs.nixd
      ];
    };
  };
}
