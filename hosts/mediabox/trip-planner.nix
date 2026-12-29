# trip-planner: a photo-first trip page (days, route cards, forecast, comments) from a few text files, for agents on
# this box. The template of the skill of the same name; it publishes through the artifactory (artifactory.nix).
# No service: trips live in eugene's home, never in this (public) repo.
{pkgs, ...}: let
  assets = pkgs.runCommand "trip-planner-assets" {} ''
    mkdir $out
    cp ${./trip-planner/style.css} $out/style.css
    cp -r ${./trip-planner/example} $out/example
  '';
  src =
    builtins.replaceStrings
    [''"TRIP_PLANNER_ASSETS", Path(__file__).parent'' ''"TRIP_PLANNER_FFMPEG", "ffmpeg"'']
    [''"TRIP_PLANNER_ASSETS", "${assets}"'' ''"TRIP_PLANNER_FFMPEG", "${pkgs.ffmpeg-headless}/bin/ffmpeg"'']
    (builtins.readFile ./trip-planner/trip_planner.py);
in {
  environment.systemPackages = [(pkgs.writers.writePython3Bin "trip-planner" {flakeIgnore = ["E501" "W503"];} src)];
  home-manager.users.eugene.home.file.".claude/skills/trip-planner/SKILL.md".source = ./trip-planner/SKILL.md;
}
