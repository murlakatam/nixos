# mediabox ports the family's phones may reach over Tailscale (mediabox is shared with them; they aren't in the tailnet).
# Not a NixOS module: nothing applies it. After a change, print the grant and paste it over the autogroup:shared one
# in the admin console (Access controls):
#   nix eval --raw -f hosts/mediabox/family-services.nix
# Public services (cloudflared) don't belong here. No emails: public repo.
let
  services = {
    artifactory = 8090;
    plex = 32400;
  };
  ports = map (p: "tcp:${toString p}") (builtins.attrValues services);
in ''
  // Family (people mediabox is shared with) -> ${builtins.concatStringsSep ", " (builtins.attrNames services)} only.
  {"src": ["autogroup:shared"], "dst": ["tag:mediabox"], "ip": ${builtins.toJSON ports}},
''
