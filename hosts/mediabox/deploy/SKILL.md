---
name: mediabox-deploy
description: Apply a NixOS config change on mediabox (switch to a new generation) by asking the user to approve it in Telegram, via `mediabox-deploy-bot request` and `status`. Use whenever an agent on mediabox has a config change to deploy, instead of sudo, nixos-rebuild, nixos-rebuild-ai, switch-to-configuration or systemctl start mediabox-deploy@.
---

# mediabox-deploy (mediabox)

Agents can build, commit and push the config. Only the user can switch to it: they approve each
deploy in Telegram. You never get sudo, and you never run `nixos-rebuild`, `switch-to-configuration`
or `systemctl start mediabox-deploy@...` (polkit refuses that for you anyway).

## Flow

1. Build first, in your worktree:
   `nix build .#nixosConfigurations.mediabox.config.system.build.toplevel --no-link`
2. Get the change onto **origin/main** (branch, review and merge as your brief says). The bot only
   deploys origin/main's current head; there is no way to choose a branch or commit.
3. Ask for the deploy:
   ```sh
   mediabox-deploy-bot request   # "requested <sha>; waiting for approval in Telegram (15 min)"
   ```
   The user gets the commit, the log and diffstat since the running generation, and Approve/Deny.
   Tell the user (and your orchestrator) that a request is waiting.
4. Check the outcome:
   ```sh
   mediabox-deploy-bot status    # pending: <sha> (<n> s left) | none
                                 # last: <sha>: deployed: ... | FAILED (exit n): ... | denied | expired
   ```
   Poll every minute or so; don't loop tightly. `nixos-version --configuration-revision` shows the
   running commit afterwards.

## What happens on Approve

Root fetches origin/main, refuses if the head moved since the request, builds it, activates it with
`switch-to-configuration test`, then health-checks sshd/tailscaled/cloudflared, sshd on LAN and
tailnet, the gateway, tailnet and github.com for up to 3 min. Pass: it becomes the boot default.
Fail: the previous generation is re-activated automatically (log says `rollback: ...`).

## Notes

- One request at a time. A new request for a newer head replaces the pending one; the same head
  answers "already waiting".
- `denied` or `expired`: don't re-request on your own; ask the user what they want.
- `FAILED`: read `/var/log/mediabox-deploy/deploy.log` and `journalctl -t mediabox-deploy`
  (readable without root), fix, push, request again.
- Bot problems: `journalctl -u mediabox-deploy-bot`. Never read or print its token.
