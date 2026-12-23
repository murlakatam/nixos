# Body of nix-update-flake and nix-update-ai (default.nix prepends flakeDir, rebuild,
# kind and inputs). Updates the inputs (none named = all) plus any extra args, then
# runs `$rebuild "<commit message>" <flakeDir>/flake.lock` and restores flake.lock
# if that fails.
#
# Holds the rebuild lock for the whole run: another rebuild committing or restoring
# flake.lock halfway through would corrupt it. The rebuild command is a separate
# process and cannot share our lock, so NIX_REBUILD_LOCK_HELD tells its _nix_locked
# that the lock is already held for it (nix-rebuild-lock.zsh).

_nix_update_core() {
    cd "$flakeDir" || return
    # A failed rebuild restores flake.lock from HEAD, which would destroy a hand edit.
    if [[ -n "$(git status --porcelain -- flake.lock)" ]]; then
        print -ru2 -- "⛔ $flakeDir/flake.lock has uncommitted changes (staged or not). Commit or restore them first."
        return 2
    fi
    print -r -- "🔄 Updating ${kind:+$kind }flake inputs in $flakeDir..."
    nix flake update "${inputs[@]}" "$@" || return

    local rc=0
    NIX_REBUILD_LOCK_HELD=1 "$rebuild" \
        "chore(flake): update ${kind:+$kind }inputs $(date +'%Y-%m-%d %H:%M')" "$flakeDir/flake.lock" || rc=$?
    if (( rc )); then
        print -ru2 -- "❌ Rebuild failed (exit $rc): restoring flake.lock"
        git restore --source=HEAD --staged --worktree flake.lock # the rebuild may have staged it
    fi
    return $rc
}

_nix_locked "${0:t}" "$*" _nix_update_core "$@"
