# langrepack-investigate <job id> [note]: a fresh Claude agent investigates one langrepack job, in a tab of the
# mediabox Herdr space "investigations" (created once from the Herdr app; this is its id on mediabox's core).
# Runs as eugene; hc, claude and langrepack come from eugene's PATH.
{pkgs, ...}: let
  investigate = pkgs.writeShellApplication {
    name = "langrepack-investigate";
    runtimeInputs = [pkgs.jq pkgs.coreutils pkgs.findutils pkgs.gnused];
    runtimeEnv.LANGREPACK_INVESTIGATE_SPACE = "spf11cfac3527865361d61e01784279989";
    text = builtins.readFile ./langrepack/investigate.sh;
  };
in {
  environment.systemPackages = [investigate];
}
