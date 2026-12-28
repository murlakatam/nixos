# opencode V2. Models come from the built-in Claude Agent provider, which runs
# `claude` from PATH with its own login; connect it once with `/connect`.
# Skills need no config: opencode reads ~/.claude/skills, .claude/skills and
# falls back to a project's CLAUDE.md. It ignores Claude's settings, so the secret denies
# are ported here.
{
  config,
  lib,
  pkgs,
  ...
}: let
  perms = config.ai.permissions;

  # Claude's global memory minus the oh-my-claudecode block, which only works in Claude Code.
  memory = let
    parts = lib.splitString "<!-- OMC:START -->" config.home.file.".claude/CLAUDE.md".text;
    afterEnd = p: lib.last (lib.splitString "<!-- OMC:END -->" p);
  in
    lib.concatStrings ([(lib.head parts)] ++ map afterEnd (lib.tail parts));

  # shortcut: built from source for the resume report (OSC 7577) that lets hc bring a
  # session back; drop when anomalyco/opencode#66586 is released and use llm-agents' opencode.
  opencode = pkgs.opencode.overrideAttrs (final: prev: {
    version = "2.6.7";
    src = pkgs.fetchFromGitHub {
      owner = "anomalyco";
      repo = "opencode";
      tag = "v${final.version}";
      hash = "sha256-pkiPyOek0zTL6rzXarDC2mvJOozJckXx/H6IpHxELoc=";
    };
    bunDeps = prev.bunDeps.overrideAttrs {
      inherit (final) version src;
      outputHash = "sha256-7kLQ0Jzj/itC3SIMnw899GAYEfnXFN37RNgq3cadj7g=";
    };
    # The web UI needs its own toolchain; only `opencode web` misses it.
    buildPhase = lib.replaceStrings ["--skip-install"] ["--skip-install --skip-web-ui"] prev.buildPhase;
    # A repo's opencode.json can remove plugins by id; guard the secrets one
    # (modules/shared/nixos/opencode-policy.nix) like the built-in policy plugin.
    postPatch =
      (prev.postPatch or "")
      + ''
        substituteInPlace packages/core/src/plugin/internal.ts \
          --replace-fail 'ConfigPolicyPlugin.Plugin.id])' 'ConfigPolicyPlugin.Plugin.id, "secrets-guard"])'
        # Repo plugin folders load before /etc and the first id wins, so only ours may use it.
        substituteInPlace packages/core/src/plugin/supervisor.ts \
          --replace-fail 'packages.set(operation.target, plugin)' 'if (plugin.id === "secrets-guard" && operation.target !== "/etc/opencode/plugins/secrets-guard.js") continue; packages.set(operation.target, plugin)'
      '';
    patches = [
      (pkgs.fetchpatch {
        url = "https://github.com/anomalyco/opencode/commit/3728e6a53cf2928b05450c2de2528e6893975edc.patch";
        includes = ["packages/cli/src/*" "packages/tui/src/*"];
        hash = "sha256-HWkPj6+tvHyQYIShzb5vtuN7HZbdaPHxypGkR8//INw=";
      })
    ];
  });

  # opencode globs match the whole value and `*` crosses `/`. Paths inside the
  # project are relative to it, so `**/` and `~/` both become a leading `*`.
  toPattern = p: lib.replaceStrings ["**/" "~/" "**"] ["*" "*" "*"] p;

  # Claude's raw `Read(p)` / `Edit(p)` rules, as {tool, path}.
  rawDenies =
    map (rule: let
      m = builtins.match "(Read|Edit)\\((.*)\\)" rule;
    in
      if m == null
      then throw "opencode.nix: can't port Claude deny rule ${rule}"
      else "${lib.toLower (lib.head m)}:${toPattern (lib.last m)}")
    perms.claudeCode.deny;

  # Same roots as Claude's Bash(*root*) rules (../shared/home/ai-permissions).
  bashRoot = p: lib.removeSuffix "*" (lib.removeSuffix ".*" (baseNameOf p));
  shellRoots = lib.subtractLists perms.claudeCode.noBashDenyRoots (lib.unique (map bashRoot perms.denyPaths));

  denies =
    lib.concatMap (p: ["read:${toPattern p}" "edit:${toPattern p}"])
    (perms.denyPaths ++ ["~/.local/share/opencode/*auth.json"])
    ++ rawDenies
    ++ map (r: "shell:*${r}*") shellRoots;

  # herdr is the only tab manager. Merged into cli.json rather than linked from the
  # store, because opencode rewrites that file itself (theme, plugins, settings).
  tabsOff = pkgs.writeShellScript "opencode-tabs-off" ''
    f=$1
    mkdir -p "''${f%/*}"
    [ -s "$f" ] || echo '{"$schema":"https://opencode.ai/v2/cli.json"}' >"$f"
    tmp=$(mktemp "$f.XXXXXX")
    if ${pkgs.jq}/bin/jq '.tabs.mode = "off"' "$f" >"$tmp"; then
      mv "$tmp" "$f"
    else
      rm "$tmp"
      echo "warning: $f is not plain JSON; set tabs.mode = \"off\" in it by hand" >&2
    fi
  '';
in {
  imports = [./opencode-sandbox.nix];

  home.packages = [(config.dotfiles.opencode-sandbox.wrap opencode)];

  home.activation.opencodeTabsOff = lib.hm.dag.entryAfter ["writeBoundary"] ''
    run ${tabsOff} "${config.xdg.configHome}/opencode/cli.json"
  '';

  # Takes the place of the ~/.claude/CLAUDE.md fallback; projects still fall back to CLAUDE.md.
  xdg.configFile."opencode/AGENTS.md" = lib.mkIf (config.dotfiles.claude-code.enable && config.dotfiles.claude-code.memory.enable) {text = memory;};
  xdg.configFile."opencode/agents/critic.md".source = ./opencode-agents/critic.md;

  xdg.configFile."opencode/opencode.json".text = builtins.toJSON ({
      "$schema" = "https://opencode.ai/config.json";
      # Share of the window kept free: compacts at 70% full (default 15%), to spare usage limits.
      compaction.buffer = "30%";
      # Policies, not `permissions`: a repo's own opencode.json can't lift them.
      # shortcut: `grep` can't be denied by path, same as `cat .env` in the shell; use an OS sandbox if that matters.
      policies =
        map (resource: {
          action = "tool.use";
          inherit resource;
          effect = "deny";
        })
        denies
        # Sandboxed hosts run agents unattended: only the Claude login and the user's
        # opencode account (Zen, Go); `model` below keeps stray runs on Claude.
        # Later statements win.
        ++ lib.optionals config.dotfiles.opencode-sandbox.enable ([
            {
              action = "provider.use";
              resource = "*";
              effect = "deny";
            }
          ]
          ++ map (resource: {
            action = "provider.use";
            inherit resource;
            effect = "allow";
          }) ["claude-agent" "opencode" "opencode-go"]);
    }
    // lib.optionalAttrs config.dotfiles.opencode-sandbox.enable {
      model = "claude-agent/sonnet";
    });
}
