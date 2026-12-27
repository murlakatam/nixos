# opencode V2. Models come from the built-in Claude Agent provider, which runs
# `claude` from PATH with its own login; connect it once with `/connect`.
# Skills need no config: opencode reads ~/.claude/skills, .claude/skills and
# falls back to CLAUDE.md. It ignores Claude's settings, so the secret denies
# are ported here.
{
  config,
  inputs,
  lib,
  pkgs,
  ...
}: let
  perms = config.ai.permissions;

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
in {
  home.packages = [inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.opencode];

  xdg.configFile."opencode/opencode.json".text = builtins.toJSON {
    "$schema" = "https://opencode.ai/config.json";
    # Policies, not `permissions`: a repo's own opencode.json can't lift them.
    # shortcut: `grep` can't be denied by path, same as `cat .env` in the shell; use an OS sandbox if that matters.
    policies =
      map (resource: {
        action = "tool.use";
        inherit resource;
        effect = "deny";
      })
      denies;
  };
}
