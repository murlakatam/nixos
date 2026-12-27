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

  wrap = opencode:
    pkgs.writeShellScriptBin "opencode" ''
      set -eu
      PATH=${lib.makeBinPath [pkgs.coreutils pkgs.findutils pkgs.gnugrep]}:$PATH
      rt=''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
      sock=$rt/opencode-ssh-agent.sock

      # /run/user: user bus, herdr and Claude sockets. /var/lib: service state and tokens.
      args=(--dev-bind / / --tmpfs "$rt" --tmpfs /var/lib --tmpfs "$HOME/.ssh" --unsetenv HC_TERMINAL_ID)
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

  config = lib.mkIf (cfg.enable && cfg.deployKeys != []) {
    systemd.user.services.opencode-ssh-agent = {
      Unit.Description = "Deploy-key agent for sandboxed opencode";
      Service = {
        ExecStartPre = "${pkgs.coreutils}/bin/rm -f %t/opencode-ssh-agent.sock";
        ExecStart = "${pkgs.openssh}/bin/ssh-agent -D -a %t/opencode-ssh-agent.sock";
        ExecStartPost = "${agentStart}";
      };
      Install.WantedBy = ["default.target"];
    };
  };
}
