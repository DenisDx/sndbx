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
