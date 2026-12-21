{
  lib,
  config,
  pkgs,
  ...
}:
with lib;
let
  cfg = config.drivers.nvidia-prime;
in {
  options.drivers.nvidia-prime = {
    enable = mkEnableOption "Enable Nvidia Prime Hybrid GPU Offload";
    amdgpuBusId = mkOption {
      type = types.str;
      default = "PCI:101:0:0";
    };
    nvidiaBusID = mkOption {
      type = types.str;
      default = "PCI:100:0:0";
    };
  };

  # This is all you need!
  config = mkIf cfg.enable {
    hardware.nvidia.prime = {
      offload = {
        enable = true;
        # This provides the `nvidia-offload` command for you.
        enableOffloadCmd = true;
      };
      amdgpuBusId = cfg.amdgpuBusId;
      nvidiaBusId = cfg.nvidiaBusID;
    };

    # nvidia-powerd: without it the driver stays at the 55 W base TGP instead of the firmware's 85+20 W
    hardware.nvidia.dynamicBoost.enable = true;

    # Steam's FHS env has PATH=/usr/bin:/bin, so the system nvidia-offload isn't visible
    # to launch options; this puts it in /usr/bin there: `nvidia-offload %command%`.
    programs.steam.extraPackages = [
      (pkgs.writeShellScriptBin "nvidia-offload" ''
        export __NV_PRIME_RENDER_OFFLOAD=1
        export __NV_PRIME_RENDER_OFFLOAD_PROVIDER=NVIDIA-G0
        export __GLX_VENDOR_LIBRARY_NAME=nvidia
        export __VK_LAYER_NV_optimus=NVIDIA_only
        exec "$@"
      '')
    ];
  };
}
