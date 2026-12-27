# opencode V2 port of the Claude hooks we rely on: ponytail, obsidian-second-brain, herd-route.
# The commands are taken from the Claude hook lists, so both agents run the same store paths.
{
  config,
  lib,
  ...
}: let
  claude = config.ai.permissions.claudeCode;
  ours = c: lib.hasInfix "herd-route" c || lib.hasInfix "-osb-" c;
  commands = hooks: lib.filter ours (map (h: h.command) hooks);

  hooks = {
    sessionStart = commands claude.sessionStartHooks;
    preBash = commands claude.preToolUseHooks;
    postWrite = commands claude.postToolUseHooks;
  };
in {
  xdg.configFile."opencode/plugins/claude-hooks.js".text = ''
    import ponytail from "${config.dotfiles.claude-plugins.ponytail.src}/.opencode/plugins/ponytail.mjs";
    const config = ${builtins.toJSON hooks};
    ${builtins.readFile ./claude-hooks.js}
  '';
}
