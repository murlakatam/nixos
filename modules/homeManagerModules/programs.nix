{
  pkgs,
  host,
  config,
  ...
}: let
  inherit (import ../../hosts/${host}/variables.nix) gitUsername gitEmail;
in {
  programs = {
    # game overlay; Shift_L+F2 records a 60s frametime log for comparing graphics settings
    mangohud = {
      enable = true;
      settings = {
        fps = true;
        frametime = true;
        frame_timing = true;
        gpu_stats = true;
        gpu_temp = true;
        vram = true;
        cpu_stats = true;
        ram = true;
        log_interval = 0; # every frame, so the summary's 1%/0.1% lows are exact
        log_duration = 60;
        output_folder = "${config.home.homeDirectory}/mangohud-logs";
      };
    };
    firefox = {
      enable = true;
      # keep the legacy profile location (new default is XDG, needs a manual move)
      configPath = ".mozilla/firefox";
      languagePacks = [
        "en-GB"
        "be"
      ];
    };
    # foot = {
    #   enable = true;
    #   server.enable = true;
    #   settings = {
    #     main = {
    #       term = "xterm-256color";
    #       font = "JetBrainsMono Nerd Font Mono:size=15";
    #       dpi-aware = "no";
    #     };
    #     mouse = {hide-when-typing = "yes";};
    #   };
    # };
    home-manager.enable = true;
    # nix-ld = {
    #   enable = true;
    #   libraries = with pkgs; [
    #     icu
    #     gmp
    #     glibc
    #     openssl
    #     stdenv.cc.cc
    #   ];
    # };

    # zathura = {
    #   enable = true;
    # };

    # hyprlock = {
    #   enable = true;
    #   settings = {
    #     general = {
    #       disable_loading_bar = true;
    #       grace = 10;
    #       hide_cursor = true;
    #       no_fade_in = false;
    #     };
    #     # background = [
    #     #   {
    #     #     path = "/home/${username}/Pictures/Wallpapers/Wall.png";
    #     #     blur_passes = 3;
    #     #     blur_size = 8;
    #     #   }
    #     # ];
    #     # image = [
    #     #   {
    #     #     path = "/home/${username}/.config/5-cm.jpg";
    #     #     size = 150;
    #     #     border_size = 4;
    #     #     border_color = "rgb(0C96F9)";
    #     #     rounding = -1; # Negative means circle
    #     #     position = "0, 200";
    #     #     halign = "center";
    #     #     valign = "center";
    #     #   }
    #     # ];
    #     # input-field = [
    #     #   {
    #     #     size = "200, 50";
    #     #     position = "0, -80";
    #     #     monitor = "";
    #     #     dots_center = true;
    #     #     fade_on_empty = false;
    #     #     font_color = "rgb(CFE6F4)";
    #     #     inner_color = "rgb(657DC2)";
    #     #     outer_color = "rgb(0D0E15)";
    #     #     outline_thickness = 5;
    #     #     placeholder_text = "Password...";
    #     #     shadow_passes = 2;
    #     #   }
    #     # ];
    #   };
    # };
    # starship = {
    #   enable = true;
    #   package = pkgs.starship;
    # };
  };
}
