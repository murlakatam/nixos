{pkgs, ...}: {
  # system level programs
  programs = {
    # allow managing GNOME settings through Home Manager
    dconf.enable = true;
    steam = {
      enable = true;
      remotePlay.openFirewall = true; # Open ports in the firewall for Steam Remote Play
      dedicatedServer.openFirewall = true; # Open ports in the firewall for Source Dedicated Server
      localNetworkGameTransfers.openFirewall = true; # Open ports in the firewall for Steam Local Network Game Transfers
      belarusian.enable = true; # Steam па-беларуску via Millennium (steam-pa-belarusku flake)
      extraCompatPackages = with pkgs; [
        proton-ge-bin
      ];
      # in the FHS env so launch options can use `mangohud %command%`
      extraPackages = [pkgs.mangohud];
    };
    belloc.enable = true; # launcher for Belarusian game translations (belloc flake)
  };
}
