---
name: family-access
description: Manage which mediabox services the family's phones can reach, and who mediabox is shared with (Tailscale node sharing). Use for "let my wife/son open X on mediabox", "add/remove a service for the family", "share mediabox with <person>", "family access", "remove someone's access".
---

# family-access — what the family's phones can reach on mediabox

mediabox is shared with each person by Tailscale node sharing. Each has their own
tailnet; they are not users of ours. Never tag their phones (tagged devices can't
use a share).

- `hosts/mediabox/family-services.nix` lists the ports. It only prints a grant;
  nothing applies it.
- The live policy is in the Tailscale admin console and only the user edits it.
  mediabox's firewall trusts `tailscale0`, so that policy is the only gate.
- `{"src": ["autogroup:owner"], "dst": ["*"], "ip": ["*"]}` is the owner's rule.
  **Never** widen its `src` to `*` or `autogroup:member`; `*` includes shared users.

This repo is public: no emails, names, invite links or keys in it or in commits.

## Add or remove a service

1. Edit `services` in `family-services.nix`. Before adding, check that the service
   has its own login or is harmless to everyone mediabox is shared with, and
   whether it trusts `Tailscale-User-*` headers (shared users get those headers
   too). Never add ssh 22, samba 445, port 80 (langrepack page),
   Radarr/Sonarr/Prowlarr/Transmission or hc unless the user explicitly confirms
   that service. Services published through cloudflared don't go in the list.
2. `nix eval --raw -f hosts/mediabox/family-services.nix` and show the user the output.
3. The user pastes it over the two "Family" lines in Access controls (JSON editor)
   and saves. Never ask for an API key or automate this.
4. Commit only that file and push to origin/main; on mediabox `git pull --ff-only`.
   The list needs no deploy (the service's own module still needs its normal one).
5. Check: from the laptop the port answers; from a family phone (Tailscale on,
   Wi-Fi off) the new URL opens and
   `http://mediabox.tail328048.ts.net/langrepack` never loads.

## Add a person

1. They sign in to Tailscale with their **own** account.
2. The user makes a non-reusable link (Machines → mediabox → ... → Share → Copy
   invite link) and sends it to them. It is a secret: never pasted to an agent.
3. They open it signed in with that same account.
4. Verify: `tailscale status --json` on mediabox has a peer with `ShareeNode: true`.
5. They must use `mediabox.tail328048.ts.net` (full name) or the 100.x address.
   Plex also needs their own Plex account with library access. If the app says the
   server is unavailable, try "Allow Insecure Connections" (untested).

## Remove a person

Machines → mediabox → Share → revoke their invite. Separately, remove their Plex access.
