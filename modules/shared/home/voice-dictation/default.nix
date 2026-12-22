# Hex (github:anomalyco/hex): local voice dictation, with NVIDIA's Belarusian FastConformer
# (CC-BY-4.0) as a Q8_0 GGUF. With followLayout.enable, Hex's model follows the GNOME keyboard
# layout: `by` → Belarusian, any other xkb layout → parakeet_unified_en (Hex downloads that one
# itself on first run).
# Shortcut: Hex's default (hold Ctrl+Alt+Space); GNOME asks once to allow it via the portal.
hex: {
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.dotfiles.voice-dictation;
  hexBin = "${config.programs.hex.package}/bin/hex";
  supportDir = "${config.xdg.dataHome}/hex";

  belarusian = pkgs.fetchurl {
    url = "https://huggingface.co/honeybadger85/stt_be_fastconformer_hybrid_large_pc-gguf/resolve/main/stt_be_fastconformer_hybrid_large_pc-Q8_0.gguf";
    hash = "sha256-Pkb1tRgalWZE4IIpbO7QJryu4icV1rSife/LdCTO0JE=";
  };
  # Hex names an imported model after the first 16 hex digits of its sha256.
  belarusianId = "3e46f5b5181a9566";

  importModel = pkgs.writeShellScript "hex-import-belarusian" ''
    [ -e ${supportDir}/models/custom/${belarusianId}.gguf ] && exit 0
    exec ${hexBin} model import ${belarusian} --name "Belarusian FastConformer"
  '';

  # Hex follows the keyboard layout itself only on other OSes.
  followLayout = pkgs.writeShellScript "hex-follow-layout" ''
    # The system gsettings first: on Ubuntu the Nix one can't read GNOME's live settings.
    export PATH=/usr/bin:$PATH:${pkgs.glib.bin}/bin
    key="org.gnome.desktop.input-sources mru-sources"
    { gsettings get $key; gsettings monitor $key; } | while read -r layouts; do
      case $layouts in
        *"[('xkb', 'by')"*) model=custom-${belarusianId} ;;
        *"[('xkb', "*) model=parakeet_unified_en ;;
        *) continue ;;
      esac
      ${hexBin} model use "$model" || true
    done
  '';
in {
  imports = [hex.homeManagerModules.default];

  options.dotfiles.voice-dictation = {
    enable = lib.mkEnableOption "Hex voice dictation with the Belarusian model";
    followLayout.enable = lib.mkEnableOption "switching Hex's model with the GNOME keyboard layout (by → Belarusian)";
  };

  config = lib.mkIf cfg.enable {
    programs.hex = {
      enable = true;
      autostart = true;
    };

    # The desktop portal refuses the global shortcut unless it finds this entry, and misses new ones in the Nix profile.
    xdg.dataFile."applications/anomaly.hex.desktop".source = "${config.programs.hex.package}/share/applications/anomaly.hex.desktop";

    systemd.user.services.hex-import-belarusian = {
      Unit.Description = "Import the Belarusian model into Hex";
      Service = {
        Type = "oneshot";
        ExecStart = "${importModel}";
        Environment = ["HEX_APPLICATION_SUPPORT_DIR=${supportDir}"];
      };
      Install.WantedBy = ["default.target"];
    };

    systemd.user.services.hex-follow-layout = lib.mkIf cfg.followLayout.enable {
      Unit = {
        Description = "Switch Hex's model with the keyboard layout";
        After = ["hex.service" "hex-import-belarusian.service"];
        PartOf = ["graphical-session.target"];
      };
      Service = {
        ExecStart = "${followLayout}";
        Restart = "on-failure";
      };
      Install.WantedBy = ["graphical-session.target"];
    };
  };
}
