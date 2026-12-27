# opencode's managed config: /etc/opencode is root-owned and its policies outrank
# the user's and any repo's, so an agent can't lift or edit them.
{
  config,
  lib,
  username,
  ...
}: let
  # What modules/homeManagerModules/opencode.nix already denies for the user.
  userPolicies =
    (builtins.fromJSON config.home-manager.users.${username}.xdg.configFile."opencode/opencode.json".text).policies;

  # shortcut: matches the command text, so `cat .e*`, `python -c` and friends get
  # through; the bubblewrap sandbox is what actually keeps the files unreadable.
  shellDenies = [
    # Decrypting with sops. `sops set` stays usable.
    "*sops -d*"
    "*sops --decrypt*"
    "*sops decrypt*"
    "*sops * -d *"
    "*sops * --decrypt*"
    "*sops exec-*"
    # Dumping the environment. `env FOO=1 cmd` stays usable.
    "env"
    "env -0"
    "*bin/env"
    "printenv*"
    "*bin/printenv*"
    "export"
    "export -p"
    "set"
    "declare -x*"
    "*/environ"
    "*/environ *"
    # .env files named outright (`process.env` and `.envrc` don't match).
    "* .env"
    "* .env *"
    "*/.env"
    "*/.env *"
    "* .env.*"
    "*/.env.*"
  ];
in {
  # Root-owned too; opencode.nix keeps a repo config from switching it off.
  environment.etc."opencode/plugins/secrets-guard.js".text = ''
    const DENY = ${builtins.toJSON (map (p: lib.removePrefix "read:" p.resource)
        (builtins.filter (p: lib.hasPrefix "read:" p.resource) userPolicies))};
    ${builtins.readFile ./opencode-secrets/guard.js}
  '';

  environment.etc."opencode/opencode.json".text = builtins.toJSON {
    "$schema" = "https://opencode.ai/config.json";
    policies =
      userPolicies
      ++ map (p: {
        action = "tool.use";
        resource = "shell:${p}";
        effect = "deny";
      })
      shellDenies
      # A repo's `plugin.use` deny must not block the guard.
      ++ [
        {
          action = "plugin.use";
          resource = "/etc/opencode/plugins/secrets-guard.js";
          effect = "allow";
        }
      ];
  };
}
