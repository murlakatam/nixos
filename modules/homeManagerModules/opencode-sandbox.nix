# Runs all of opencode (TUI, service, its tools) in bubblewrap, so secret files and
# the ways out of the sandbox aren't there to read. Deny rules match text; this doesn't.
# Children inherit it, including the background service the TUI starts.
# shortcut: network is shared, the claude/opencode logins stay readable (opencode needs
# them) and $HOME stays writable; use a separate user if that matters.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.dotfiles.opencode-sandbox;
  keys = lib.concatMapStringsSep " " (k: "\"$HOME/.ssh/${k}\"") cfg.deployKeys;

  # An agent holding only the deploy keys: the sandbox can push with them but not read them.
  agentStart = pkgs.writeShellScript "opencode-ssh-add" ''
    export SSH_AUTH_SOCK="$XDG_RUNTIME_DIR/opencode-ssh-agent.sock"
    for _ in $(${pkgs.coreutils}/bin/seq 50); do
      [ -S "$SSH_AUTH_SOCK" ] && break
      ${pkgs.coreutils}/bin/sleep 0.1
    done
    ${pkgs.openssh}/bin/ssh-add ${keys}
  '';

  # Inside the sandbox `hc` is only this: a report handed to the broker outside.
  hcShim = pkgs.writeShellScriptBin "hc" ''
    if [ "''${1-}" != send ] || [ $# -lt 3 ]; then
      echo "sandboxed: only 'hc send <terminal> <text>' works here" >&2
      exit 2
    fi
    target=$2
    shift 2
    # The laptop is not an hc machine of a sandboxed host: its `report` command goes there.
    case $target in proartp16/*) exec report "$target" "$*" ;; esac
    out=$(printf '%s\n%s' "$target" "$*" | ${pkgs.socat}/bin/socat -t 60 - "UNIX-CONNECT:$OPENCODE_REPORT_SOCK")
    echo "$out"
    [ "$out" = sent ]
  '';

  broker = pkgs.writeShellScript "opencode-report" ''
    PATH=${lib.makeBinPath [pkgs.coreutils pkgs.jq pkgs.procps]}:$PATH
    HC_LS_SEND=${config.home.profileDirectory}/bin/hc
    ${builtins.readFile ./opencode-report.sh}
  '';

  # What a worker is: a private server, so these models are its alone.
  workerLaunch = pkgs.writeShellScript "opencode-worker-run" ''
    export OPENCODE_CONFIG_CONTENT=${lib.escapeShellArg (builtins.toJSON {
      default_agent = "plan";
      agents.plan.model = cfg.worker.planModel;
      agents.build.model = cfg.worker.buildModel;
      # The task file is outside the project.
      permissions = [
        {
          action = "external_directory";
          resource = "~/.local/state/opencode-worker/*";
          effect = "allow";
        }
      ];
    })}
    exec ${config.home.profileDirectory}/bin/opencode --standalone
  '';

  workerBroker = pkgs.writeShellScript "opencode-worker-broker" ''
    PATH=${lib.makeBinPath [pkgs.coreutils pkgs.findutils pkgs.gnugrep pkgs.jq pkgs.procps pkgs.util-linux]}:$PATH
    HC=${config.home.profileDirectory}/bin/hc
    LAUNCH=${workerLaunch}
    ${builtins.readFile ./opencode-worker.sh}
  '';

  workerShim = pkgs.writeShellScriptBin "opencode-worker" ''
    if [ $# -lt 1 ] || [ $# -gt 2 ]; then
      echo "usage: opencode-worker <project folder> [task file]  (default: task on stdin)" >&2
      exit 2
    fi
    dir=$(${pkgs.coreutils}/bin/realpath -e -- "$1") || exit 2
    out=$({
      printf '%s\n%s\n' "$dir" "''${OPENCODE_REPORT_FROM-}"
      ${pkgs.coreutils}/bin/cat -- "''${2:--}"
    } | ${pkgs.socat}/bin/socat -t 60 - "UNIX-CONNECT:$OPENCODE_WORKER_SOCK")
    echo "$out"
    [[ $out == started\ * ]]
  '';

  reportService = description: env: {
    Unit.Description = description;
    Service = {
      ExecStart = "${broker}";
      Environment = env;
      StandardInput = "socket";
      StandardError = "journal";
      # A peer that never finishes its report doesn't keep a broker around.
      RuntimeMaxSec = 60;
    };
  };

  wrap = opencode:
    pkgs.writeShellScriptBin "opencode" ''
      set -eu
      caller_path=$PATH
      PATH=${lib.makeBinPath [pkgs.coreutils pkgs.findutils pkgs.gnugrep]}:$PATH
      rt=''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
      sock=$rt/opencode-ssh-agent.sock

      # $HOME is read-only: rc files, systemd units, ~/.local (hc and nix state the shell
      # loads, direnv approvals, python site-packages) and ~/.claude can't be planted
      # for the user or an unsandboxed claude. Project folders and opencode's own stay
      # writable; caches and Claude's state are private to the sandbox.
      own=$HOME/.local/share/opencode-sandbox
      mkdir -p "$own/cache" "$own/claude" "$HOME/.local/share/opencode" "$HOME/.local/state/opencode" "$HOME/.cache"
      args=(--dev-bind / / --ro-bind "$HOME" "$HOME")
      writable=()
      for d in "$HOME"/* "$HOME"/.[!.]*; do
        if [ -d "$d" ] && [ ! -L "$d" ]; then
          case ''${d##*/} in
            .config | .ssh | .local | .cache | .claude | .nix-defexpr | .npm) ;;
            *) writable+=("$d") ;;
          esac
        fi
      done
      for d in "''${writable[@]}" "$own" "$HOME/.local/share/opencode" "$HOME/.local/state/opencode"; do
        args+=(--bind "$d" "$d")
      done
      args+=(--bind "$own/cache" "$HOME/.cache" --setenv CLAUDE_CONFIG_DIR "$own/claude")
      args+=(--setenv npm_config_cache "$HOME/.cache/npm")

      # A repo's git config and hooks run code in the user's own git (fsmonitor, filters,
      # sshCommand), so existing ones are read-only. Every folder down to them is bound,
      # parents first, so none can be moved aside and replaced.
      # shortcut: repos created after launch aren't covered.
      anchors=() frozen=()
      while IFS= read -r -d "" g; do
        d=''${g%/.git}
        for top in "''${writable[@]}"; do
          case $d/ in "$top"/*) while [ "$d" != "$top" ]; do anchors+=("$d"); d=''${d%/*}; done ;; esac
        done
        if [ -d "$g" ]; then
          mkdir -p "$g/hooks" 2>/dev/null || true
          anchors+=("$g")
          frozen+=("$g/config" "$g/config.worktree" "$g/hooks" "$g"/worktrees/*/commondir "$g"/worktrees/*/config.worktree)
        else
          frozen+=("$g")
        fi
        # Claude reads these from a project, with their hooks and MCP servers.
        frozen+=("''${g%/.git}/.claude/settings.json" "''${g%/.git}/.claude/settings.local.json" "''${g%/.git}/.mcp.json" "''${g%/.git}/.envrc")
      done < <([ ''${#writable[@]} = 0 ] || find "''${writable[@]}" -maxdepth 4 \( -name node_modules -prune \) -o -name .git -print0 -prune 2>/dev/null)
      while IFS= read -r d; do [ -z "$d" ] || args+=(--bind "$d" "$d"); done < <(printf '%s\n' "''${anchors[@]}" | sort -u)
      for f in "''${frozen[@]}"; do args+=(--ro-bind-try "$f" "$f"); done
      # Tracking a remote branch writes .git/config, which `git worktree add` would fail on.
      args+=(--setenv GIT_CONFIG_COUNT 1 --setenv GIT_CONFIG_KEY_0 branch.autoSetupMerge --setenv GIT_CONFIG_VALUE_0 false)

      # /run/user: user bus, herdr and Claude sockets. /var/lib: service state and tokens.
      args+=(--tmpfs "$rt" --tmpfs /var/lib --tmpfs "$HOME/.ssh")
      # mediabox's search indexes (public catalogue data, world-readable) are let back in.
      for d in /var/lib/anibel-index /var/lib/baravik-index; do args+=(--ro-bind-try "$d" "$d"); done
      # The report broker is the one socket let back in.
      report=$rt/opencode-report.sock
      [ ! -S "$report" ] || args+=(--bind "$report" "$report")
      args+=(--unsetenv HC_TERMINAL_ID --setenv OPENCODE_REPORT_SOCK "$report")
      # Who is reporting. opencode gives each session's shells the environment of the TUI it is open in.
      # shortcut: a session no TUI has opened (a subagent) gets the tab that started the service.
      args+=(--setenv OPENCODE_REPORT_FROM "''${HC_TERMINAL_ID-}")
      args+=(--setenv PATH "${hcShim}/bin:$caller_path")
      ${lib.optionalString cfg.worker.enable ''
        worker=$rt/opencode-worker.sock
        [ ! -S "$worker" ] || args+=(--bind "$worker" "$worker")
        args+=(--setenv OPENCODE_WORKER_SOCK "$worker")
        args+=(--setenv PATH "${workerShim}/bin:${hcShim}/bin:$caller_path")
      ''}
      for f in "$HOME"/.ssh/known_hosts "$HOME"/.ssh/*.pub; do args+=(--ro-bind-try "$f" "$f"); done
      for d in /tmp/ssh-*; do [ ! -d "$d" ] || args+=(--tmpfs "$d"); done
      if [ -S "$sock" ]; then
        args+=(--bind "$sock" "$sock" --setenv SSH_AUTH_SOCK "$sock")
      else
        args+=(--unsetenv SSH_AUTH_SOCK)
      fi

      # In the user namespace root's files belong to nobody, and ssh refuses an included
      # config it doesn't trust. Drop the includes (systemd's ssh proxy) so git can push.
      t=$(mktemp "$rt/opencode-ssh_config.XXXXXX")
      grep -v '^ *Include ' /etc/ssh/ssh_config >"$t" || true
      mv -f "$t" "$rt/opencode-ssh_config"
      args+=(--ro-bind "$rt/opencode-ssh_config" "$(readlink -f /etc/ssh/ssh_config)")

      # An empty regular file, not /dev/null: git still accepts it.
      mask() { [ ! -e "$1" ] || args+=(--ro-bind ${pkgs.emptyFile} "$1"); }
      mask /run/docker.sock
      mask "$HOME/.zsh_history"
      mask "$HOME/.bash_history"
      mask "$HOME/.netrc"
      mask "$HOME/.config/gh/hosts.yml"
      # shortcut: only files that exist at launch, in the project and dotfiles.
      roots=("$HOME/dotfiles")
      [ "$PWD" = "$HOME" ] || roots+=("$PWD")
      while IFS= read -r -d "" f; do mask "$f"; done < <(
        find "''${roots[@]}" -maxdepth 4 \( -name node_modules -o -name .git \) -prune -o -type f \
          \( -name .env -o -name '.env.*' ! -name '*.example' -o -name secrets.toml -o -name 'secrets.*.toml' \) \
          -print0 2>/dev/null
      )

      # Refuses to run unsandboxed: a bwrap failure is opencode failing.
      exec ${pkgs.bubblewrap}/bin/bwrap "''${args[@]}" -- ${opencode}/bin/opencode "$@"
    '';
in {
  options.dotfiles.opencode-sandbox = {
    enable = lib.mkEnableOption "bubblewrap around opencode";
    deployKeys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "Private keys in ~/.ssh that agents may use (through an agent) but not read.";
    };
    tailnetReport = {
      from = lib.mkOption {
        type = lib.types.str;
        default = "";
        description = "Tailnet IP that may send reports over TCP (mediabox). Empty: no listener.";
      };
      listen = lib.mkOption {
        type = lib.types.str;
        default = "";
        description = "This host's tailnet IP:port for that listener.";
      };
    };
    worker = {
      enable = lib.mkEnableOption "`opencode-worker`: sandboxed agents open sandboxed opencode tabs through a broker";
      planModel = lib.mkOption {
        type = lib.types.str;
        default = "claude-agent/opus";
        description = "Model of a worker's plan agent, which it starts in.";
      };
      buildModel = lib.mkOption {
        type = lib.types.str;
        default = "claude-agent/sonnet";
        description = "Model of a worker's build agent.";
      };
    };
    wrap = lib.mkOption {
      type = lib.types.functionTo lib.types.package;
      readOnly = true;
      internal = true;
      default =
        if cfg.enable
        then wrap
        else lib.id;
    };
  };

  config = lib.mkMerge [
    # Independent of the sandbox: the laptop listens without running one.
    (lib.mkIf (cfg.tailnetReport.from != "") {
      systemd.user.sockets.tailnet-report = {
        Unit.Description = "Report-only hc broker for mediabox";
        Socket = {
          ListenStream = cfg.tailnetReport.listen;
          # tailscale0 may come up after the user session.
          FreeBind = true;
          Accept = true;
          MaxConnections = 8;
        };
        Install.WantedBy = ["sockets.target"];
      };
      systemd.user.services."tailnet-report@" = reportService "Report from mediabox" [
        "REPORT_FROM=${cfg.tailnetReport.from}"
        "REPORT_LABEL=mediabox"
      ];
    })
    (lib.mkIf (cfg.enable && cfg.worker.enable) {
      systemd.user.sockets.opencode-worker = {
        Unit.Description = "Worker broker for sandboxed opencode";
        Socket = {
          ListenStream = "%t/opencode-worker.sock";
          SocketMode = "0600";
          Accept = true;
          MaxConnections = 4;
        };
        Install.WantedBy = ["sockets.target"];
      };
      systemd.user.services."opencode-worker@" = {
        Unit.Description = "Start a sandboxed opencode worker";
        Service = {
          ExecStart = "${workerBroker}";
          StandardInput = "socket";
          StandardError = "journal";
          RuntimeMaxSec = 60;
        };
      };
      xdg.configFile."opencode/skills/herdr-subagent/SKILL.md".source = ./opencode-worker-skill.md;
    })
    (lib.mkIf cfg.enable {
      # For the user's own shells: fsmonitor is how a planted repo runs code from a mere
      # `git status`, including repos the sandbox created after launch.
      home.sessionVariables = {
        GIT_CONFIG_COUNT = "1";
        GIT_CONFIG_KEY_0 = "core.fsmonitor";
        GIT_CONFIG_VALUE_0 = "false";
      };
      systemd.user.sockets.opencode-report = {
        Unit.Description = "Report-only hc broker for sandboxed opencode";
        Socket = {
          ListenStream = "%t/opencode-report.sock";
          SocketMode = "0600";
          Accept = true;
        };
        Install.WantedBy = ["sockets.target"];
      };
      systemd.user.services."opencode-report@" = reportService "Report from sandboxed opencode" [];

      systemd.user.services.opencode-ssh-agent = lib.mkIf (cfg.deployKeys != []) {
        Unit.Description = "Deploy-key agent for sandboxed opencode";
        Service = {
          ExecStartPre = "${pkgs.coreutils}/bin/rm -f %t/opencode-ssh-agent.sock";
          ExecStart = "${pkgs.openssh}/bin/ssh-agent -D -a %t/opencode-ssh-agent.sock";
          ExecStartPost = "${agentStart}";
        };
        Install.WantedBy = ["default.target"];
      };
    })
  ];
}
