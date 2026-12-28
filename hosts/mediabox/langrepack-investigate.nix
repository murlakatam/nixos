# langrepack-investigate <job id> [note]: a fresh sandboxed opencode agent investigates one langrepack job, in a tab of the
# mediabox Herdr space "investigations" (created once from the Herdr app; this is its id on mediabox's core).
# Runs as eugene; hc, zsh and langrepack come from eugene's PATH.
# The web page's "Investigate" button only records a request in the job (langrepack investigating --request, as
# langrepack-web); eugene's path unit below sees jobs/ change and starts the oldest request (--pending).
{
  config,
  pkgs,
  ...
}: let
  eugene = config.home-manager.users.eugene;
  investigate = pkgs.writeShellApplication {
    name = "langrepack-investigate";
    runtimeInputs = [pkgs.jq pkgs.coreutils pkgs.findutils pkgs.gnused pkgs.util-linux];
    runtimeEnv = {
      LANGREPACK_INVESTIGATE_SPACE = "spf11cfac3527865361d61e01784279989";
      LANGREPACK_OPENCODE = "${eugene.home.profileDirectory}/bin/opencode";
    };
    text = builtins.readFile ./langrepack/investigate.sh;
  };
in {
  environment.systemPackages = [investigate];

  assertions = [
    {
      assertion = eugene.dotfiles.opencode-sandbox.enable;
      message = "langrepack-investigate hands untrusted notes to opencode: it needs dotfiles.opencode-sandbox";
    }
  ];

  home-manager.users.eugene.systemd.user = {
    paths.langrepack-investigate = {
      Unit.Description = "langrepack: start investigations requested on the web page";
      Path.PathChanged = "/srv/media/Transmission/repack/jobs";
      Install.WantedBy = ["default.target"];
    };
    services.langrepack-investigate = {
      Unit = {
        Description = "langrepack: pass on answers, resume interrupted investigations, start requested ones";
        After = ["herdr-core-autostart.service"];
        # a deploy leaves a running one alone (sd-switch: keep the old), and with Type=exec does not wait for it
        X-RestartIfChanged = false;
        # the timer saves many job files in a burst; systemd's default start limit (5 in 10 s) then failed the path
        # unit for good (unit-start-limit-hit) and web requests sat unseen. A run with nothing to do takes a moment.
        StartLimitIntervalSec = 0;
      };
      Service = {
        Type = "exec";
        ExecStart = "${investigate}/bin/langrepack-investigate --pending";
        # eugene's profile: hc, zsh; the system: langrepack
        Environment = ["PATH=/etc/profiles/per-user/eugene/bin:/run/current-system/sw/bin"];
      };
    };
    # at boot, and for what no job change announces: an agent that ended or was cut off, an answer or start that had to wait
    timers.langrepack-investigate = {
      Unit.Description = "langrepack: look after investigations";
      Timer = {
        OnStartupSec = "1min";
        OnUnitInactiveSec = "10min";
      };
      Install.WantedBy = ["timers.target"];
    };
  };
}
