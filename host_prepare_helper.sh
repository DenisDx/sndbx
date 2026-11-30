#!/usr/bin/env bash
# Execute one root-reviewed helper selected by exact identifier.
set -Eeuo pipefail

readonly helper_root="/usr/local/libexec/sndbx-host-helpers"

main() {
    [[ $# -eq 1 ]] || {
        printf 'Usage: %s <helper-id>\n' "$0" >&2
        exit 2
    }
    local helper_id="$1"
    [[ "$helper_id" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
        printf 'Invalid host helper identifier.\n' >&2
        exit 1
    }
    (( EUID == 0 )) || {
        printf 'The host helper dispatcher must run as root.\n' >&2
        exit 1
    }
    local root_owner root_mode helper path_owner path_mode
    root_owner="$(stat -c '%u:%g' -- "$helper_root")"
    root_mode="$(stat -c '%a' -- "$helper_root")"
    [[ "$root_owner" == "0:0" && $((8#$root_mode & 8#022)) -eq 0 ]] || {
        printf 'Host helper directory is not root-owned and protected.\n' >&2
        exit 1
    }
    helper="${helper_root}/${helper_id}"
    [[ -f "$helper" && ! -L "$helper" ]] || {
        printf 'Approved host helper is not installed: %s\n' "$helper_id" >&2
        exit 1
    }
    path_owner="$(stat -c '%u:%g' -- "$helper")"
    path_mode="$(stat -c '%a' -- "$helper")"
    [[ "$path_owner" == "0:0" &&
       $((8#$path_mode & 8#022)) -eq 0 &&
       $((8#$path_mode & 8#100)) -ne 0 ]] || {
        printf 'Host helper must be root-owned and not group/world writable.\n' >&2
        exit 1
    }
    exec "$helper"
}

main "$@"
