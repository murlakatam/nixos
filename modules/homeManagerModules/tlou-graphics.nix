# The Last of Us Part I graphics settings, managed from Nix so profiles can be compared
# (MangoHud logs) and rolled back with a Home Manager generation.
# Each switch overwrites screeninfo.cfg (previous copy kept as .bak), so in-game menu
# changes are lost on the next switch: put them here instead. Switch with the game closed.
{
  config,
  lib,
  pkgs,
  ...
}: let
  # 73537766 = Steam account id
  dir = "${config.home.homeDirectory}/.local/share/Steam/steamapps/compatdata/1888930/pfx/drive_c/users/steamuser/Saved Games/The Last of Us Part I/users/73537766";

  # profile 1: 2026-12-22 baseline settings (textures 2). Values are verbatim game format.
  settings = {
    WindowMode = "1";
    MonitorIndex = "0";
    WindowX = "0";
    WindowY = "0";
    WindowWidth = "3840";
    WindowHeight = "2400";
    BorderlessWidth = "0";
    BorderlessHeight = "0";
    AspectRatioMode = "0";
    DeviceId = "0x2820";
    DeviceLastVersionPlayed = "105";
    AntiAliasMode = "0";
    FrameGenerationMode = "0";
    ScalingMode = "2"; # DLSS
    RenderScale = "1.000000";
    ScalingQuality = "0";
    ScalingSharpnessDLSS = "0.000000";
    ScalingSharpnessFSR = "0.350000";
    NonScalingSharpness = "0.000000";
    GraphicsPreset = "6"; # the value the game wrote for a custom mix
    ChromaticAberration = "1.000000";
    FilmGrain = "1.000000";
    LensDirt = "1.000000";
    AnimationQuality = "0";
    AmbientNpcDensity = "1";
    AiQuality = "0";
    FramerateCap = "0.000000";
    Brightness = "0.000000";
    Gamma = "50.000000";
    Blackpoint = "0.000000";
    ScreenSafe = "1.000000";
    HDREnabled = "0";
    UserVsync = "1";
    UncappedFramerate = "1";
    UltraWidePillarBoxesMode = "2";
    PlayerNotifiedOfHDR = "0";
    HDRContrast = "50.000000";
    DrawDistance = "0.700000";
    DistanceCullingScaleNear = "0.500000";
    DistanceCullingThresholdNear = "25.000000";
    FgLod = "0.250000";
    CharacterLod = "0.525000";
    BgLod = "0.250000";
    FgTextureQuality = "2";
    CharacterTextureQuality = "2";
    BgTextureQuality = "2";
    EffectsTextureQuality = "2";
    TextureStreaming = "0";
    TextureFiltering = "0";
    TextureSampling = "0";
    AmbientShadowQuality = "0";
    SunShadowRes = "0.675000";
    SunShadowDistance = "0";
    EnableImageBasedLighting = "0";
    SpotShadowRes = "0.450000";
    PointShadowRes = "0.450000";
    LightQuality = "1";
    EnableBounceLighting = "0";
    ScreenSpaceShadowQuality = "0";
    EnableDynamicScreenSpaceShadows = "0";
    ContactShadowQuality = "0";
    EnableSSAO = "0";
    SSAODenoiseQuality = "0";
    EnableSSDO = "0";
    EnableSSCT = "0";
    EnableSSR = "0";
    SSRAccuracy = "0.000000";
    SSRDistance = "0.000000";
    SSRReflectionQuality = "0.000000";
    RTReflectionQuality = "0";
    EnableRTCloudReflections = "0";
    EnableSSSSS = "0";
    RefractionQuality = "1";
    DoFMode = "0";
    DofQuality = "0.500000";
    BloomRes = "0";
    MotionBlurQuality = "0";
    MotionBlurResolution = "0";
    ParticleDensity = "1";
    VolumetricsQuality = "0";
    LensFlareQuality = "0";
    CameraMouseSensitivityX = "0.500000";
    CameraMouseSensitivityY = "0.500000";
    AimMouseSensitivityX = "0.500000";
    AimMouseSensitivityY = "0.500000";
    SnipeMouseSensitivityX = "0.250000";
    SnipeMouseSensitivityY = "0.250000";
    AudioLatency = "0";
  };

  # shortcut: keys come out alphabetically, not in the game's order; the game rewrites its own order on exit.
  file = pkgs.writeText "screeninfo.cfg" (lib.concatStrings (lib.mapAttrsToList (k: v: "${k}=${v}\n") settings));
in {
  home.activation.tlouGraphics = lib.hm.dag.entryAfter ["writeBoundary"] ''
    if [ -d "${dir}" ]; then
      if [ -f "${dir}/screeninfo.cfg" ]; then run cp "${dir}/screeninfo.cfg" "${dir}/screeninfo.cfg.bak"; fi
      run install -m644 ${file} "${dir}/screeninfo.cfg"
    fi
  '';
}
