# langrepack-investigate <job id> [note]: a fresh Claude agent investigates one langrepack job, in a tab of the
# mediabox Herdr space "investigations" (created once from the Herdr app; this is its id on mediabox's core).
# Runs as eugene; hc, claude and langrepack come from eugene's PATH.
# The web page's "Investigate" button only records a request in the job (langrepack investigating --request, as
# langrepack-web); eugene's path unit below sees jobs/ change and starts the oldest request (--pending).
{pkgs, ...}: let
  investigate = pkgs.writeShellApplication {
    name = "langrepack-investigate";
    runtimeInputs = [pkgs.jq pkgs.coreutils pkgs.findutils pkgs.gnused pkgs.util-linux];
    runtimeEnv.LANGREPACK_INVESTIGATE_SPACE = "spf11cfac3527865361d61e01784279989";
    text = builtins.readFile ./langrepack/investigate.sh;
  };
in {
  environment.systemPackages = [investigate];

  home-manager.users.eugene.systemd.user = {
    paths.langrepack-investigate = {
      Unit.Description = "langrepack: start investigations requested on the web page";
      Path.PathChanged = "/srv/media/Transmission/repack/jobs";
      Install.WantedBy = ["default.target"];
    };
    services.langrepack-investigate = {
      Unit = {
        Description = "langrepack: start the oldest requested investigation (one at a time)";
        # the timer saves many job files in a burst; systemd's default start limit (5 in 10 s) then failed the path
        # unit for good (unit-start-limit-hit) and web requests sat unseen. A run with nothing to do takes a moment.
        StartLimitIntervalSec = 0;
      };
      Service = {
        Type = "oneshot";
        ExecStart = "${investigate}/bin/langrepack-investigate --pending";
        # eugene's profile: hc, claude, zsh; the system: langrepack
        Environment = ["PATH=/etc/profiles/per-user/eugene/bin:/run/current-system/sw/bin"];
      };
    };
  };
}
