{
  config,
  pkgs,
  ...
}: {
  users.users.eugene = {
    isNormalUser = true;
    extraGroups = ["wheel"];
    shell = pkgs.zsh;
    openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBj11v6lmLPZOP/oC/TZyhKECdUMDVfDNX2XwkXZHG3M"
      # Herdr mobile app (attach to hc terminals from the phone).
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIL4kymskwmAVRVt89dSGzy6fudEyhlDhx+UsezH/f+GN herdr-mobile"
    ];
  };
  programs.zsh.enable = true;
  # Per-repo write deploy keys (private keys generated on this box, never copied); GitHub
  # allows a deploy key on one repo only, hence one alias each. Separate aliases, so plain github.com (forwarded agent, private flake inputs) is unaffected.
  # The dotfiles checkout's origin is git@github-nixos:murlakatam/nixos.git.
  programs.ssh.extraConfig = ''
    Host github-nixos
      HostName github.com
      HostKeyAlias github.com
      User git
      IdentityFile ~/.ssh/id_ed25519_github_nixos
      IdentitiesOnly yes
    # Write deploy key for murlakatam/brain only (knowledge-base vault sync, see herdr.nix).
    Host github-brain
      HostName github.com
      HostKeyAlias github.com
      User git
      IdentityFile ~/.ssh/id_ed25519_github_brain
      IdentitiesOnly yes
    # READ-ONLY deploy key for murlakatam/herdr-nix (private flake input), so mediabox can
    # build its own config without a forwarded agent. Switching still needs sudo.
    Host github-herdr-nix
      HostName github.com
      HostKeyAlias github.com
      User git
      IdentityFile ~/.ssh/id_ed25519_github_herdr_nix
      IdentitiesOnly yes
  '';
  # flake.nix fetches git+ssh://git@github.com/murlakatam/herdr-nix; route it via the alias above.
  programs.git = {
    enable = true;
    config.url."ssh://git@github-herdr-nix/murlakatam/herdr-nix".insteadOf = "ssh://git@github.com/murlakatam/herdr-nix";
  };
  # sudo is authenticated by a YubiKey FIDO2 SSH key (ed25519-sk) in the forwarded agent:
  # pam_rssh asks the agent for a signature and the YubiKey signs only on a touch. A plain
  # forwarded key no longer gives sudo, so an agent process that finds a forwarded socket
  # cannot sudo silently. Only the sk key below is trusted (root-owned /etc file, not the
  # login keys in /etc/ssh/authorized_keys.d). The private key handle stays on the laptop.
  security.pam.rssh = {
    enable = true;
    settings.auth_key_file = "/etc/ssh/sudo_sk_keys.d/$ruser";
  };
  security.pam.services.sudo.rssh = true;
  environment.etc."ssh/sudo_sk_keys.d/eugene".source = ./sudo-sk.pub;
  security.sudo.wheelNeedsPassword = true;
  # Fallback: without the sk key (no agent, no touch), sudo asks eugene's Unix password (pam_unix after
  # rssh). Its yescrypt hash lives in sops (`mkpasswd -m yescrypt`), so a reinstall
  # gets it too. mutableUsers = true: activation never overwrites an existing hash, so after
  # changing the sops value also run `sudo usermod -p "$(sudo cat <secret path>)" eugene`.
  sops.secrets.eugene-password.neededForUsers = true;
  users.users.eugene.hashedPasswordFile = config.sops.secrets.eugene-password.path;
}
