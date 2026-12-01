## Reviewed host preparation helpers

Affected: SPEC.md section 4.3, "Creation sequence", step 2 and the host
preparation statement in section 7.1.
Approval: 2026-11-30 request to implement every assignment in proposal_1.md.
State: implemented
Change: host preparation configured by `host_prepare_helper_id` is dispatched
only through a reviewed root-owned helper in
`/usr/local/libexec/sndbx-host-helpers`; a mutable script inside an image
checkout is never executed by host sudo. Existing
`host_prepare_script` values are migration aliases for the same helper ID and
their image-local paths are never resolved or executed.
Reference: proposal_1.md A5, docs/HOST_OPERATIONS.md, docs/IMAGES.md

## Portable backup controls

Affected: SPEC.md section 4.7, backup configuration in section 6.1, and the
Web UI dashboard.
Approval: 2026-11-30 request to implement proposal_backup_v2.md and the
operator approval to restart managed VMs during testing.
State: implemented
Change: backups remain disabled by default, but root/image/VM layers can
inherit and override destination, interval or UTC calendar schedule,
free-space reserve, VM-size warning and portable-content mode. Portable mode
cold-stops only its VM and produces one verified, self-contained archive of
the image context and approved external mounts; one trusted restore command
creates a missing VM on a clean sndbx host. Dashboard status exposes VM size,
archive size, run state, next schedule and persistent warnings.
Reference: proposal_backup_v2.md, README.md and TEST.md

## Distribution-safe examples

Affected: all examples that identify user-supplied images or host-local paths
in `SPEC.md`.
Approval: 2026-12-01 explicit requirement that versioned distribution files
must not contain names, paths, addresses or tokens of VMs absent from Git.
State: confirmed requirement (not yet consolidated into the protected baseline)
Change: distribution specifications and examples must describe only tracked
demo images or abstract placeholders. Local VM identifiers, external shares,
absolute host paths and ports must remain in ignored configuration or
operator records. The protected baseline is not edited in place by the
implementation agent.
