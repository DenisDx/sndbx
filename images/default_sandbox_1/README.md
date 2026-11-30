# Default sandbox: SSH keys and shared files

[Russian version](README.ru.md). Host paths below are relative to the sndbx
repository, not to this image directory.

**Trust requirement:** anyone able to replace files in the SSH sync share can
change who has root SSH access to the guest. The example overlay uses `0777`
on the exchange directory. That is not safe for key synchronization on a
multi-user host. Do not enable this arrangement on an untrusted share.
Do not store sensitive data in a world-writable exchange directory.

## Key sources

1. **At start:** `on_system_start` reads `sandbox_cfg.ssh_keys` from
   `SNDBX_CONTEXT_JSON`. A nonempty list replaces `/root/.ssh/authorized_keys`
   (directory `0700`, file `0600`, `root:root`). With no configured keys the
   hook leaves the current file alone. Editing startup keys takes effect at
   the next hook invocation.
2. **While running:** the hook attempts to enable `sndbx-ssh-sync.timer` on
   systems with systemd. The timer starts after five seconds, then invokes
   `sndbx-ssh-sync.service` every 30 seconds. The helper reads
   `/root/shared/.ssh-sync.json`, an object with a `keys` array of public
   key strings. A nonempty sync list **replaces**, not appends to, the
   guest's authorized keys. Missing files and empty lists do not revoke keys.
   OpenSSH does not need a restart.
3. **Combined:** startup keys provide a baseline; a trusted sync file can
   replace it without restarting the VM. Removing the sync file does not
   automatically restore the baseline. Do not rely on the timer without
   checking its status in the guest.

## Mounts and exchange

The [overlay](sndbx.overlay.json5) shows the `sandbox-1` configuration and
its demo sibling. The host `.ssh` directory under
`shared/default_sandbox_1/` mounts at `/root/.ssh`; the adjacent `shared/`
directory mounts at `/root/shared`, both read/write. The `host_mode` on a
directory mount is applied by the manager as an octal mode on the host;
guest permissions alone cannot protect a writable host directory.

For ordinary data exchange, write `job.json` under
`shared/default_sandbox_1/shared/`, read it in the guest at `/root/shared/job.json`,
and write the result beside it as `result.json`. The host sees the result
immediately. A key-sync file uses this same mapping but must come from a
trusted writer. The SSH public-key list uses the form `{"keys":["ssh-ed25519 …"]}`.

## Diagnostics

- In the guest: `systemctl status sndbx-ssh-sync.timer`,
  `systemctl list-timers sndbx-ssh-sync.timer` and
  `journalctl -u sndbx-ssh-sync -n 20`. The unit files are in
  `/etc/systemd/system/`. The helper and its shell wrapper are
  `/root/.ssh/sync-from-share.py` and `/root/.ssh/sync-from-share.sh`.
- To verify the active key set, inspect `/root/.ssh/authorized_keys` and its
  ownership and mode. Running the sync helper manually **changes** active
  keys if it finds a nonempty sync list.
- On the host, inspect ownership and mode with
  `stat ./shared/default_sandbox_1/shared/`; also inspect the permissions
  of parent directories before treating a mount as trusted.
