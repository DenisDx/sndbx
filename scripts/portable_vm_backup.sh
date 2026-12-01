#!/usr/bin/env bash
# Built-in portable writer. sndbx supplies only read-only mounts below /input.
set -Eeuo pipefail

cd /input
members=(manifest.json image)
shopt -s nullglob
members+=(external-*)

exec tar --create --gzip --file=- --numeric-owner --acls --xattrs --sparse \
    --one-file-system "${members[@]}"
