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
  # TUI, tmux or local app, so tuicr runs in its own hc terminal, which the user opens from the
  # laptop (this host can't ask the laptop's app to show it). Blocks until tuicr exits, as the
  # wrapper expects.
  tuicrTerminalRun = pkgs.writeShellScript "tuicr-hc-terminal" ''
    t=$(hc run --bg --no-notify --json "$@" | ${pkgs.jq}/bin/jq -r '.address // empty')
    [ -n "$t" ] || { echo "[tuicr] could not start tuicr in herdr-core" >&2; exit 1; }
    echo "[tuicr] open it: peek mediabox/$t in the laptop's Herdr app, or 'hc attach $t' here" >&2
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
    from=''${HC_TERMINAL_ID:-''${OPENCODE_REPORT_FROM-}} # the second one inside the opencode sandbox
    out=$(printf '%s\n' "$target" ''${from:+"from=$from"} "$*" |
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
        # "herdr subagent" / opusplan: a sandboxed worker tab (Opus plans, Sonnet builds).
        worker.enable = true;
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

          `tuicr-wrapper` runs tuicr in its own hc terminal and prints its address. Tell the user to
          peek `mediabox/<t>` in the laptop's Herdr app (or `hc attach <t>` over SSH), with
          `report` if your caller is on the laptop. The wrapper keeps blocking until tuicr exits.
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
