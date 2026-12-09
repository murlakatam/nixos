# mediabox-deploy-bot: Telegram approval for mediabox-deploy@<sha> (./deploy.nix).
# Agents (uid gate: eugene) run `mediabox-deploy-bot request --summary TEXT` (always origin/main's
# head) or `... status [SHA]`, over /run/mediabox-deploy-bot/sock. The bot DMs the owner the commit,
# the agent's summary and a compare link, with one-shot Approve/Deny buttons (15 min), then each
# state change (approved, deployed, failed + rollback, denied, expired, superseded). The client
# (as the agent's user) starts a detached `watch` that hc-sends those changes to $HC_TERMINAL_ID.
# Approve: the bot user starts mediabox-deploy@<sha>.service, the only unit polkit lets it start.
# Own bot (BotFather), token in sops deploy-bot-token. The owner must /start the bot once.
# Audit: journalctl -u mediabox-deploy-bot, /var/log/mediabox-deploy/deploy.log.
{
  config,
  inputs,
  pkgs,
  ...
}: let
  user = "mediabox-deploy-bot";
  bot = pkgs.writers.writePython3Bin "mediabox-deploy-bot" {flakeIgnore = ["E501"];} (builtins.readFile ./deploy/deploy_bot.py);
in {
  # `nixos-version --configuration-revision` tells the bot which commit is running.
  system.configurationRevision = inputs.self.rev or null;

  environment.systemPackages = [bot];
  # Skill for agents on this box (request/status flow; no sudo, no nixos-rebuild).
  home-manager.users.eugene.home.file.".claude/skills/mediabox-deploy/SKILL.md".source = ./deploy/SKILL.md;

  sops.secrets.deploy-bot-token.restartUnits = ["mediabox-deploy-bot.service"];

  users.users.${user} = {
    isSystemUser = true;
    group = user;
  };
  users.groups.${user} = {};

  security.polkit.extraConfig = ''
    // mediabox-deploy-bot may start mediabox-deploy@<40-hex sha>.service and nothing else.
    polkit.addRule(function (action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          subject.user == "${user}" &&
          action.lookup("verb") == "start" &&
          /^mediabox-deploy@[0-9a-f]{40}\.service$/.test(action.lookup("unit"))) {
        return polkit.Result.YES;
      }
    });
  '';

  systemd.services.mediabox-deploy-bot = {
    description = "Telegram approval for mediabox-deploy (socket /run/mediabox-deploy-bot/sock)";
    wantedBy = ["multi-user.target"];
    wants = ["network-online.target"];
    after = ["network-online.target"];
    path = [pkgs.git config.systemd.package];
    environment = {
      DEPLOY_BOT_OWNER = "680033455"; # Eugene's Telegram user id (not secret)
      DEPLOY_BOT_USERS = "eugene";
      HOME = "/var/lib/mediabox-deploy-bot";
    };
    serviceConfig = {
      ExecStart = "${bot}/bin/mediabox-deploy-bot serve";
      User = user;
      Group = user;
      LoadCredential = ["token:${config.sops.secrets.deploy-bot-token.path}"];
      StateDirectory = "mediabox-deploy-bot";
      StateDirectoryMode = "0700";
      RuntimeDirectory = "mediabox-deploy-bot";
      RuntimeDirectoryMode = "0755";
      Restart = "on-failure";
      RestartSec = 30;
      # Hardening: outbound HTTPS (Telegram, GitHub) and D-Bus to systemd; nothing else.
      RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
      NoNewPrivileges = true;
      CapabilityBoundingSet = "";
      ProtectKernelTunables = true;
      ProtectKernelModules = true;
      ProtectControlGroups = true;
      LockPersonality = true;
      RestrictNamespaces = true;
      SystemCallFilter = ["@system-service"];
    };
  };
}
