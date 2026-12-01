# Built-in backup controls and portable VM restore

Status: completed
Approval: 2026-11-30 operator approved implementation and a controlled
restart of all managed machines for testing.

## Scope and evidence

Make the built-in scheduler the single owner of backup schedules, storage checks,
publication and dashboard status. A VM needs only an **Enable backups** checkbox;
an image author can optionally customize what is backed up. No host timer or
per-VM script is required for the default case.

The [original design](proposal_backup.md) remains the V1 delivery record. The
following gaps were verified in the checkout:

- [BackupManager](src/backup.py) understands only `enabled`, `interval_hours`
  and `full_every`. The manager fixes its destination at `<root>/backup/<image>`;
  the privileged helper has a separately provisioned root. Jobs use elapsed
  intervals and are initially due immediately. Full/incremental chains,
  per-image locking and publication logic already exist; reuse them.
- [Application startup](src/app.py) discards the manager if no jobs are
  enabled. [Settings](src/settings/runtime.py) do not live-apply backup edits.
  The existing [overlay merge](src/settings/overlays.py) already gives the
  root's per-VM values precedence over the image's values.
- [Monitoring](src/monitoring.py) reports Docker writable-layer size and free
  space on the source filesystem. Neither measures persistent VM data or space
  at an overridden destination. Backup results contain archive bytes, but the
  [dashboard](src/webui_server.py) has no backup status or storage alarms.
- V1 copies a live image directory, not external bind mounts. An optional VM used a
  separate cold-backup job for good reason: it covers two external workspaces
  and excludes old backups inside the home. During implementation that timer
  was disabled and its files removed before enabling the built-in portable
  backend. The installed
  privileged helper also differs from the [repository version](prepare_backup_permissions.sh).
  Do not simply enable V1 or update the helper against live data.

## Configuration and defaults

Resolve each setting from **built-in defaults → root `backup` defaults → image
`sandboxes.items.<id>.backup` → root `sandboxes.items.<id>.backup`**. Merge
provided fields, not whole blocks; `false` is an explicit override. Keep
activation per VM, off when unspecified. The checkbox writes only the per-VM
`enabled` field through the existing authenticated, revision-checked settings
API. It must work when enabling the first job and must not restart any VM.

Proposed root example (field names are draft):

```json5
backup: {
  directory: "./backup",
  daily_at_utc: "03:00",
  full_every: 7,
  min_free_gib: 50,
  warn_vm_data_gib: 50,
}
```

- Without a configured calendar time, retain the existing 24-hour interval
  default. Keep existing explicit `interval_hours` schedules working. Calendar
  and interval are alternative schedule selectors: the highest layer specifying
  either wins; reject both in the same layer. Keep `full_every` semantics for
  GNU tar. For calendar jobs persist the last scheduled slot: at most one
  catch-up after downtime, no duplicate on service restart or settings save.
- `directory` is a destination **root**; append the validated `local_image_id`
  once. Resolve relative paths against the sndbx root, `~/` against the service
  user's home (never root's), and accept absolute paths. Reject a destination
  inside a source, unsafe links, and unavailable configured mounts; never
  silently write to another filesystem. Changing destination starts an
  independent generation; do not move, prune or invalidate old archives.
- Thresholds use GiB (`2^30` bytes), compared as integer bytes before display
  rounding. Both thresholds inherit and can be overridden per VM. Existing
  enabled V1 jobs keep their backend and restore format unless explicitly
  migrated. Coalesce only identical effective jobs for a shared image;
  report conflicting policies instead of backing up the same state twice.
- Add a separate **Back up scripts and external files** checkbox
  (`backup.include_scripts_and_external_files`, default `false`, same override
  order). It selects archive contents; it never enables a schedule by itself.
  When off, archive the VM's persistent data, not its whole build context
  or external host mounts. V1 archived the image directory: show this scope
  change when migrating a V1 job, and preserve its old restore chains.

## Storage controls and Web UI

| Condition | Required behavior |
|---|---|
| Before **any** backup, available bytes on its actual destination filesystem are **below** `min_free_gib` | Skip before stopping the VM, starting a script, creating a temporary archive, rotating files or advancing chain state. Show a persistent red dashboard banner naming the VM, destination, free space and threshold. Equality passes. An inaccessible or unmeasurable destination is a separate blocking error, not zero or success. |
| Space changes after the preflight | Per operator decision, the threshold is **start-only**, not a reservation or mid-run kill switch. Normal write/ENOSPC failures must discard unpublished output, retain the last good chain, resume a previously running VM and show the failure. |
| VM persistent data **exceeds** `warn_vm_data_gib` | Show a persistent warning naming the VM, measured size and threshold. Equality does not warn. This does **not** prevent a backup and applies even when backups or dashboard monitoring are switched off. |
| Backup size | Display the last successful archive size and total published archive bytes in this VM's effective store. Do not count temporary files as successful backups. No archive-size cap or extra size alarm was requested. |

Measure host-allocated bytes in the VM's own persistent data (including caches
and rollback copies), not an estimate of compressed backup size. For an image
with a portable home, measure its `data/`; include VM-owned managed volumes
without counting a shared inode twice. Do not follow symlinks or charge an
external/shared vault, Docker base image or the destination store to the VM.
Identify coverage or inaccessible sources as partial/unknown, never as zero.
Run bounded, cached scans off the request path for stopped as well as running
VMs; expose measurement time. Refresh active alarms without waiting for the
next nightly run. A page reload must not dismiss them; clear them when their
condition clears. Show next run, last result/time and current status beside
the checkbox. Reuse dashboard polling and settings authorization; do not
expose secrets, raw helper output or arbitrary filesystem browsing.

## Execution and trust boundaries

Keep the default file-level GNU tar backend. For customized images, propose
one optional image script that streams an archive to stdout, with diagnostics
on stderr. Run it in an isolated reader, **not** in the host manager shell,
with no Docker socket, host sudo, network or writable source mounts. Supply
only explicitly authorized read-only sources. The manager owns the clock,
cold stop/resume, free-space preflight, private staging, verification, atomic
publication and retention. A script cannot choose a host write path or report
success in place of archive verification. Do not log the binary stream.

An override is not permission for root to write into a user-controlled path.
Keep privileged operations confined to provisioned roots; use service-user
publication for user-owned destinations such as `~/backup/`. Reject unsupported
helper versions/destinations explicitly. Never grant recursive ACLs to make a
backup or execute editable image code with host authority.

## Portable restore on a clean sndbx

With the checkbox **on**, a successful recovery point must be independently
deployable. Produce a self-contained full tar archive, not an incremental
requiring a `.snar`, older archives, the original Git remote or a running
source VM. `full_every` applies to the incremental backend, not this mode.

**Clean-target baseline:** `images/` initially contains exactly the two
directories shipped in Git: `default_sandbox_1/` and `mcp_toolbox_1/`.
Assume **nothing from the operator-supplied VM exists**: no checkout, image directory,
Docker image or build cache for it, container, volume, registration, VM-specific
environment file, or external workspace contents. The one portable archive is
the only source of VM-specific material. Network access is for ordinary base
images and build dependencies, not for fetching that VM's source.

- Archive the **whole image directory** under `images/<local_image_id>/`,
  including dotfiles, untracked local scripts, build context, overlay,
  configuration and active data. Do not select files by Git or a fixed
  list of filenames. Preserve relative paths, symlinks without dereferencing,
  hard links, numeric UID/GID, modes, ACLs and xattrs. Only documented
  exclusions apply (for example: historical backups and specified caches);
  never exclude all `.sqlite`, `*.bak` or files merely containing `backup`.
- Include the contents of authorized external file/directory binds separately,
  by logical mount ID, with their guest destinations and access modes. Record
  an image-local source only once. An unapproved or unreadable required source
  blocks portable publication: do not claim a partial archive is deployable.
- Include a versioned manifest with archive layout, exclusions, integrity
  information, sandbox/image IDs, build inputs, mount mappings and the scoped
  registration/overrides needed by sndbx. Account for referenced environment
  values: carry VM-private configuration securely and identify host-provided
  inputs explicitly. Never copy the host's whole `.env`, root configuration,
  sessions, credentials for other VMs or privileged helpers. Treat the archive
  as sensitive.
- **Operator workflow:** copy the archive to a clean, compatible sndbx host,
  then invoke **one trusted restore command shipped with sndbx** (proposed:
  `scripts/restore_backup.py ARCHIVE --root /path/to/sndbx`). No preinstalled
  OpenClaw, manual JSON editing or copying individual files. Docker/Kata,
  compatible filesystem metadata support and access to build dependencies
  are prerequisites; an offline Docker image export is **not** required.
  The command may accept one path mapping/environment file for host-specific
  differences; report all missing inputs before modifying the installation.
  Create missing VM and external workspace directories from the archive;
  never require the operator to pre-create a sandbox or install OpenClaw.
- Verify and extract into empty staging; reject path traversal, escaping
  links, unsafe special files, conflicting sandbox IDs, mounts and ports.
  Never blindly unpack tar at `/`, overwrite existing workspaces, install host
  sudo rules, or run an archived unpack script with host privileges. Restore
  metadata without a recursive permission reset. Register only the restored
  sandbox in the destination root configuration through the supported settings
  path, build from the restored image context and start through sndbx. Validate
  readiness before reporting success. On failure keep other VMs and existing
  data intact and make a retry possible without duplicate registration.

## Implementation and cutover

- [x] Extend descriptor/types, defaults and resolution; keep an idle scheduler
  available and wake it on committed backup settings changes. Preserve existing
  image locks and add the common preflight to scheduled and manual entry points.
- [x] Add cached measurements and structured status; implement the checkbox
  and banners. Implement the confined script contract and verify both
  backends on disposable data before production use.
- [x] Implement portable archive/restore and the separate contents checkbox.
  Set `include_scripts_and_external_files: true` in the optional image overlay
  at V2 cutover; leave the generic default off.
- [x] Configure **only one** optional VM: daily at 03:00 UTC, destination
  `<sndbx-root>/backup/<local-image-id>/`, and three verified daily archives,
  cold backup of active home, image configuration and both external workspaces.
  Preserve the image's documented exclusion policy:
  omit historical update captures, maintenance runs, recovery database copies
  and top-level caches; retain active databases and local overrides. Resume only
  the originally running, same container; leave a previously stopped VM stopped.
  Preserve owners, modes, ACLs and xattrs.
- [x] Rehearse a restore into empty staging. At cutover ensure the old job is
  idle, suspend its timer, then enable the built-in job and verify its first
  run. Use the same per-image exclusion lock during handover. On failure,
  disable the new job before restoring the timer. Never run both schedulers,
  overwrite the verified recovery copy or prune unrelated/legacy archives.
  Document actual behavior in the host and image guides after implementation.

## Implementation result

Implemented in the built-in scheduler, settings runtime, dashboard and the
`scripts/restore_backup.py` command. Focused backup/UI/restore tests and the
full regression suite pass. Manual and scheduled portable runs were verified,
including source-VM resumption and exclusion of documented recovery trees.
A clean-target restore rehearsal validated image registration, external path
remapping and restored SQLite files without starting a duplicate fixed-name VM.

## Acceptance and verification

1. Cover absent settings, all three config layers, explicit `false`, invalid
   schedules, first/last checkbox toggles and restart catch-up. Unrelated VMs
   retain their effective settings. Generic opt-in works without a script.
2. With source and destination on different filesystems, exercise one byte
   below, equal to and above each 50 GiB threshold and a per-VM override.
   Verify side effects **and** rendered banners, including persistence on
   reload, clearing after recovery, and low-space refusal before cold stop.
3. Verify sizes with known allocated files, hard links and an external mount;
   unreadable data must not produce a healthy zero. Last/total archive bytes
   exclude failed staging and remain correct after rotation and service restart.
4. Exercise ENOSPC after a successful preflight, script failure, cancellation,
   path rejection and a destination change. The old restore chain and guest
   permissions survive; a failed run publishes and rotates nothing.
5. Restore a default full-plus-incremental chain and a portable full archive.
   Verify both external trees, SQLite checks on restored copies, exclusions,
   running/stopped state, retention of three daily points and exactly one
   active schedule. Record actual results separately from these criteria.
6. On a disposable **clean sndbx**, assert the exact two-directory baseline
   above and absence of optional-VM artifacts in Docker, the host config and
   external storage **before** copying one portable archive. Run the restore
   command; verify that it creates the third image directory
   `images/<local-image-id>/` and the new sandbox registration without
   changing either demo's files or configuration. Verify a locally added untracked script and hidden file,
   executable bits, numeric UID/GID `1002:1002`, ACLs/xattrs, active SQLite
   integrity, both external workspaces at remapped host paths, and an actual
   Gateway/console response without contacting production integrations. Verify
   that internal rollback copies are absent. Repeat with the checkbox off:
   data-only archives must not claim portable restore. A corrupt archive or
   conflicting target must fail without overwriting existing files.
