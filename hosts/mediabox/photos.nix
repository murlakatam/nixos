# Photos and home videos: one tree on the 8TB subvolume @photos, mounted at /srv/photos (disko.nix).
# Served read-only by the Samba Photos share (samba.nix).
{
  mediabox.samba.photos.enable = true;
}
