# Default sandbox: SSH keys and shared files

[Russian version](README.ru.md). Host paths below are relative to the sndbx
repository, not to this image directory.

**Trust requirement:** the writable data exchange is never an SSH credential
source. The host configuration is the only bundled key authority.

## Key sources

1. **At start/restart:** with `ssh_keys_managed: true`, `on_system_start`
   replaces `/root/.ssh/authorized_keys` from the trusted `ssh_keys` value.
   The list is exact: an empty list revokes every key.
2. **Upgrade:** the hook disables and removes the legacy
   `sndbx-ssh-sync.timer`, service and helpers.
3. **Isolation:** each sandbox receives its own guest `/root/.ssh`; no host
   `.ssh` directory or writable exchange key file is mounted there.

## Mounts and exchange

The [overlay](sndbx.overlay.json5) shows the `sandbox-1` configuration and
its demo sibling. Only ordinary data mounts at `/root/shared`; the example
host mode is `0750`.

For ordinary data exchange, write `job.json` under
`shared/default_sandbox_1/shared/`, read it in the guest at `/root/shared/job.json`,
and write the result beside it as `result.json`. The host sees the result
immediately. SSH key JSON files under this mount have no special meaning.

## Diagnostics

- Verify that the legacy timer is absent after restart.
- Inspect `/root/.ssh/authorized_keys`, ownership and mode in the guest.
- On the host, inspect ownership and mode with
  `stat ./shared/default_sandbox_1/shared/`; also inspect the permissions
  of parent directories before treating a mount as trusted.
