# ai-ask: the one place on mediabox that talks to an AI provider. Callers connect to /run/ai-ask.sock (members of
# group ai-ask only), send one JSON request and get one JSON reply (protocol: ai-ask/ai_ask.py). Only this unit
# holds the credential; to swap the provider, replace ask() there and the credential and model here.
{
  config,
  inputs,
  lib,
  pkgs,
  ...
}: let
  claude = inputs.llm-agents.packages.${pkgs.stdenv.hostPlatform.system}.claude-code;
  app = pkgs.writers.writePython3Bin "ai-ask" {flakeIgnore = ["E501"];} (builtins.readFile ./ai-ask/ai_ask.py);
  # The unit's binary only exists once the test passed.
  tested = pkgs.runCommand "ai-ask-tested" {} ''
    cp ${./ai-ask/ai_ask.py} ai_ask.py
    cp ${./ai-ask/test_ai_ask.py} test_ai_ask.py
    ${pkgs.python3}/bin/python3 test_ai_ask.py
    ln -s ${app} $out
  '';
in {
  options.services.ai-ask.model = lib.mkOption {
    type = lib.types.str;
    default = "haiku";
    description = "Model that answers every ai-ask request (a `claude --model` name).";
  };

  config = {
    users.groups.ai-ask = {};
    sops.secrets.baravik-index-claude-token = {}; # Claude Code OAuth token (`claude setup-token`)

    systemd.sockets.ai-ask = {
      description = "ai-ask requests";
      wantedBy = ["sockets.target"];
      socketConfig = {
        ListenStream = "/run/ai-ask.sock";
        SocketGroup = "ai-ask";
        SocketMode = "0660";
        Accept = true;
        MaxConnections = 4;
      };
    };

    systemd.services."ai-ask@" = {
      description = "ai-ask: one AI request";
      restartIfChanged = false; # a deploy must not cut off a running request
      unitConfig.CollectMode = "inactive-or-failed";
      environment = {
        AI_ASK_CLAUDE = "${claude}/bin/claude";
        AI_ASK_MODEL = config.services.ai-ask.model;
        HOME = "/tmp"; # claude keeps its config here; private, gone after the request
        CLAUDE_CODE_DISABLE_ATTACHMENTS = "1"; # else an @path in a prompt puts that file into it, even without tools
        DISABLE_AUTOUPDATER = "1";
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = "1";
      };
      serviceConfig = {
        ExecStart = "${tested}/bin/ai-ask";
        StandardInput = "socket";
        StandardOutput = "socket";
        StandardError = "journal";
        LoadCredential = ["token:${config.sops.secrets.baravik-index-claude-token.path}"];
        RuntimeMaxSec = 660; # the backend gives up after 600
        DynamicUser = true;
        User = "ai-ask-backend"; # the default would be "ai-ask", the callers' group
        UMask = "0077";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        NoNewPrivileges = true;
        CapabilityBoundingSet = "";
        RestrictAddressFamilies = ["AF_UNIX" "AF_INET" "AF_INET6"];
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectKernelLogs = true;
        ProtectControlGroups = true;
        ProtectClock = true;
        ProtectHostname = true;
        ProtectProc = "invisible";
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        SystemCallArchitectures = "native";
        SystemCallFilter = ["@system-service" "~@privileged"];
        Nice = 10;
      };
    };
  };
}
