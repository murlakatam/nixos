# langrepack: add Russian/English audio from a donor release to a Belarusian (baravik) base, in sync.
# Slice 1 (sync proof): CLI only, `langrepack probe` / `langrepack merge`; no service, no swap.
# Design: ~/migration/docs/lang-repack-design.md. Tracker: ~/migration/docs/langrepack-TODO.md.
{pkgs, ...}: let
  ffmpeg = pkgs.ffmpeg-headless;
  src =
    builtins.replaceStrings
    [''"LANGREPACK_FFMPEG", "ffmpeg"'' ''"LANGREPACK_FFPROBE", "ffprobe"'' ''"LANGREPACK_MKVMERGE", "mkvmerge"'']
    [
      ''"LANGREPACK_FFMPEG", "${ffmpeg}/bin/ffmpeg"''
      ''"LANGREPACK_FFPROBE", "${ffmpeg}/bin/ffprobe"''
      ''"LANGREPACK_MKVMERGE", "${pkgs.mkvtoolnix-cli}/bin/mkvmerge"''
    ]
    (builtins.readFile ./langrepack/langrepack.py);
  langrepack =
    pkgs.writers.writePython3Bin "langrepack" {
      libraries = [pkgs.python3Packages.numpy];
      flakeIgnore = ["E501"];
    }
    src;
in {
  environment.systemPackages = [langrepack];
}
