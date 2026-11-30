#!/usr/bin/env bash
# Root-owned helper for a single safe sndbx archive operation.
set -Eeuo pipefail

readonly config_dir="/etc/sndbx-backup-helper"

read_config() {
    local name="$1"
    local value
    IFS= read -r value < "${config_dir}/${name}"
    printf '%s' "$value"
}

validate_arguments() {
    [[ $# -eq 3 ]] || {
        printf 'Usage: %s <local-image-id> <full|incremental> <archive-name>\n' "$0" >&2
        exit 2
    }
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
        printf 'Invalid local image id.\n' >&2
        exit 1
    }
    [[ "$2" == "full" || "$2" == "incremental" ]] || {
        printf 'Invalid archive type.\n' >&2
        exit 1
    }
    [[ "$3" =~ ^${1}-[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}\.[0-9]{3}Z-${2}\.tar\.gz$ ]] || {
        printf 'Invalid archive name.\n' >&2
        exit 1
    }
}

require_directory_below() {
    local path="$1"
    local root="$2"
    [[ -d "$path" && ! -L "$path" && "$path" == "${root}/"* ]] || {
        printf 'Unsafe configured path: %s\n' "$path" >&2
        exit 1
    }
}

recover_pending_generation() {
    local pending="${state_dir}/generation.pending"
    [[ -e "$pending" || -L "$pending" ]] || return 0
    [[ -f "$pending" && ! -L "$pending" ]] || {
        printf 'Unsafe pending backup generation.\n' >&2
        exit 1
    }

    local archive_name archive_type work_snapshot marker journal
    IFS=$'\t' read -r archive_name archive_type work_snapshot < "$pending"
    [[ "$archive_name" =~ ^${image_id}-[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}\.[0-9]{3}Z-(full|incremental)\.tar\.gz$ ]] || exit 1
    [[ "$archive_type" == "full" || "$archive_type" == "incremental" ]] || exit 1
    [[ "$work_snapshot" == "${state_dir}/."*".snar."* ]] || exit 1
    local final_archive="${backup_dir}/${archive_name}"

    [[ -s "$final_archive" && ! -L "$final_archive" ]] || {
        printf 'Discarding pending backup generation without a completed archive.\n' >&2
        rm -f -- "$work_snapshot" "$final_archive" "$pending"
        return 0
    }
    if [[ -f "$work_snapshot" && ! -L "$work_snapshot" ]]; then
        mv -f -- "$work_snapshot" "$snapshot_path"
        chown root:root "$snapshot_path"
        chmod 0600 "$snapshot_path"
    elif [[ ! -f "$snapshot_path" || -L "$snapshot_path" ]]; then
        printf 'Pending backup generation lost its snapshot.\n' >&2
        exit 1
    fi
    marker="${backup_dir}/.${image_id}.generation.json"
    journal="${backup_dir}/.${archive_name}.generation.json"
    {
        printf '{"archive":"%s","archive_type":"%s","snapshot_sha256":"%s"}\n' \
            "$archive_name" "$archive_type" \
            "$(sha256sum -- "$snapshot_path" | cut -d" " -f1)"
    } > "${marker}.tmp"
    chown "root:$service_gid" "${marker}.tmp"
    chmod 0640 "${marker}.tmp"
    mv -f -- "${marker}.tmp" "$marker"
    cp -- "${marker}" "${journal}.tmp"
    mv -f -- "${journal}.tmp" "$journal"
    rm -f -- "$pending"
}

main() {
    validate_arguments "$@"
    (( EUID == 0 )) || {
        printf 'This helper must run as root through its sudoers rule.\n' >&2
        exit 1
    }

    local image_id="$1"
    local archive_type="$2"
    local archive_name="$3"
    local images_root backup_root state_root service_uid service_gid source_dir backup_dir state_dir
    images_root="$(realpath -- "$(read_config images-root)")"
    backup_root="$(realpath -- "$(read_config backup-root)")"
    state_root="$(realpath -- "$(read_config state-root)")"
    service_uid="$(read_config service-uid)"
    service_gid="$(read_config service-gid)"
    [[ "$service_uid" =~ ^[0-9]+$ ]] || {
        printf 'Configured service UID is invalid.\n' >&2
        exit 1
    }
    [[ "$service_gid" =~ ^[0-9]+$ ]] || {
        printf 'Configured service GID is invalid.\n' >&2
        exit 1
    }
    require_directory_below "$images_root" "$(dirname -- "$images_root")"
    require_directory_below "$backup_root" "$(dirname -- "$backup_root")"
    require_directory_below "$state_root" "$(dirname -- "$state_root")"

    source_dir="$(realpath -- "${images_root}/${image_id}")"
    [[ -d "$source_dir" && ! -L "$source_dir" && "$source_dir" == "${images_root}/"* ]] || {
        printf 'Image directory is unsafe or missing.\n' >&2
        exit 1
    }
    backup_dir="${backup_root}/${image_id}"
    install -d --owner root --group "$service_gid" --mode 0750 "$backup_dir"
    backup_dir="$(realpath -- "$backup_dir")"
    [[ "$backup_dir" == "${backup_root}/"* ]] || {
        printf 'Backup directory resolves outside configured backup root.\n' >&2
        exit 1
    }
    state_dir="${state_root}/${image_id}"
    install -d --owner root --group root --mode 0700 "$state_dir"
    exec 9>"${state_dir}/backup.lock"
    flock --nonblock 9 || {
        printf 'A backup helper is already running for this image.\n' >&2
        exit 1
    }
    local snapshot_path="${state_dir}/${image_id}.snar"
    local work_snapshot
    local temp_archive
    local staging_dir="${backup_root}/.staging/${image_id}"
    install -d --owner root --group root --mode 0700 "${backup_root}/.staging" "$staging_dir"
    work_snapshot="$(mktemp "${state_dir}/.${image_id}.snar.XXXXXX")"
    temp_archive="$(mktemp "${staging_dir}/.${image_id}.tar.XXXXXX")"
    cleanup() {
        rm -f -- "${work_snapshot:-}" "${temp_archive:-}"
    }
    trap cleanup EXIT
    recover_pending_generation

    if [[ "$archive_type" == "incremental" ]]; then
        [[ -f "$snapshot_path" && ! -L "$snapshot_path" ]] || {
            printf 'Missing root-owned incremental snapshot.\n' >&2
            exit 1
        }
        cp -- "$snapshot_path" "$work_snapshot"
    else
        rm -f -- "$work_snapshot"
    fi

    exec 8< "$source_dir"
    local pinned_source
    pinned_source="$(realpath -- "/proc/$$/fd/8")"
    [[ "$pinned_source" == "${images_root}/${image_id}" ]] || {
        printf 'Image directory changed while it was being opened.\n' >&2
        exit 1
    }
    local transform="s|^\\.$|${image_id}|;s|^\\./|${image_id}/|"
    tar --create --gzip \
        "--listed-incremental=${work_snapshot}" \
        "--file=${temp_archive}" \
        "--transform=${transform}" \
        --directory "/proc/$$/fd/8" .

    local final_archive="${backup_dir}/${archive_name}"
    [[ ! -e "$final_archive" && ! -L "$final_archive" ]] || {
        printf 'Archive destination already exists.\n' >&2
        exit 1
    }
    chown "root:$service_gid" "$temp_archive"
    chmod 0640 "$temp_archive"
    local pending="${state_dir}/generation.pending"
    printf '%s\t%s\t%s\n' "$archive_name" "$archive_type" "$work_snapshot" > "${pending}.tmp"
    chown root:root "${pending}.tmp"
    chmod 0600 "${pending}.tmp"
    mv -f -- "${pending}.tmp" "$pending"
    mv -- "$temp_archive" "$final_archive"
    recover_pending_generation
    trap - EXIT
    printf 'Created %s\n' "$final_archive"
}

main "$@"
