# mediabox-deploy: root-only switch to a pushed origin/main commit, with test activation,
# health check and automatic rollback. Script and steps: ./deploy/mediabox-deploy.sh.
# Start (root): systemctl start mediabox-deploy@main   (or @<40-hex sha>, must be origin/main's head)
# Log: /var/log/mediabox-deploy/deploy.log, journalctl -u 'mediabox-deploy@*'.
# No polkit rule: starting the unit needs root. The approval path comes in a later slice.
{
  config,
  lib,
  pkgs,
  ...
}: let
  mediabox-deploy = pkgs.writeShellApplication {
    name = "mediabox-deploy";
    runtimeInputs = with pkgs; [
      bash # health check: timeout 3 bash -c "... /dev/tcp ..."
      coreutils
      curl
      gawk
      git
      iproute2
      iputils
      jq
      openssh
      util-linux
      config.nix.package
      config.systemd.package
      config.services.tailscale.package
    ];
    text = builtins.readFile ./deploy/mediabox-deploy.sh;
  };
  cloudflaredUnits = map (id: "cloudflared-tunnel-${id}.service") (lib.attrNames config.services.cloudflared.tunnels);
  # GitHub's published ed25519 host key (checked against ssh-keyscan and ~/.ssh/known_hosts).
  githubKnownHosts = pkgs.writeText "github-known-hosts" ''
    github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl
  '';
in {
  environment.systemPackages = [mediabox-deploy];

  systemd.services."mediabox-deploy@" = {
    description = "Deploy origin/main commit %i to mediabox (test, health check, switch or rollback)";
    # Never restarted or stopped by the activation it performs.
    restartIfChanged = false;
    stopIfChanged = false;
    environment = {
      HOME = "/var/lib/mediabox-deploy";
      # Public repo over https; the root clone is fetched and pinned here, never from a user tree.
      REPO_URL = "https://github.com/murlakatam/nixos.git";
      # Private flake input herdr-nix (git+ssh): the existing read-only deploy key. Its content is
      # pinned by flake.lock's narHash, so whoever can edit that key file cannot change what builds.
      GIT_SSH_COMMAND = "ssh -F /dev/null -i /home/eugene/.ssh/id_ed25519_github_herdr_nix -o IdentitiesOnly=yes -o UserKnownHostsFile=${githubKnownHosts} -o StrictHostKeyChecking=yes";
      # users.nix rewrites that URL (/etc/gitconfig insteadOf) to an ssh_config alias, which
      # -F /dev/null cannot resolve.
      GIT_CONFIG_NOSYSTEM = "1";
      LAN_IF = "lan0";
      HEALTH_UNITS = lib.concatStringsSep " " (["sshd.service" "tailscaled.service"] ++ cloudflaredUnits);
      HEALTH_TIMEOUT = "180";
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${mediabox-deploy}/bin/mediabox-deploy %i";
      ExecStopPost = "${mediabox-deploy}/bin/mediabox-deploy --rollback";
      StateDirectory = "mediabox-deploy";
      StateDirectoryMode = "0700";
      LogsDirectory = "mediabox-deploy";
      TimeoutStartSec = "2h";
    };
  };
}
