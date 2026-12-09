# anibel: look up Belarusian dubs/subs on anibel.net (anime + cinema) for agents on this box.
# Step 1: read-only `anibel search` / `anibel show` (public GraphQL + player API, no login, no media parsing).
# Later steps add fetch (staging dir, own user) and add (import via arr-tools).
{pkgs, ...}: let
  anibel = pkgs.writers.writePython3Bin "anibel" {flakeIgnore = ["E501"];} (builtins.readFile ./anibel/anibel.py);
in {
  environment.systemPackages = [anibel];
  home-manager.users.eugene.home.file.".claude/skills/anibel/SKILL.md".source = ./anibel/SKILL.md;
}
