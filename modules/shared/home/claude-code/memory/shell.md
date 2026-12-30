## Shell: zsh on every machine

The user's shell is zsh. Every command you give them to paste must work in zsh:

- Quote anything with `#`, `?`, `*` or `[`: `nix run 'nixpkgs#iw'`, `nix build '.#thing'`, `curl 'https://x/y?z=1'`.
- `2>&1 >/dev/null` still prints stdout (multios). To silence both, use `>/dev/null 2>&1`.
