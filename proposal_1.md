# Host control and data integrity: audit follow-up

Status: in_progress

## Scope and requirements

These are **unimplemented** assignments from a source audit of the host
manager, its shipped image defaults and provisioning scripts. Severity is
priority for remediation, not a claim that a deployed host was compromised.
Preserve external contracts in [SPEC.md](SPEC.md) and
[Interfaces](docs/INTERFACES.md); obtain approval for changes to defaults or
protocols. Existing product features such as fine-grained ACLs remain on the
[roadmap](ROADMAP.md). No production host, session, VM or archive is a test fixture.

## Implementation plan and acceptance checks

| ID / priority | Evidence and consequence | Assignment and acceptance |
|---|---|---|
| A1 · High: privileged archive publication | [Root helper](prepare_backup_permissions.sh), `main`: the destination directory is service-user-owned; root validates and later opens, renames and changes ownership/mode by pathname. A resolved-path check is not a lasting ownership boundary. | Stage and finalize in a root-controlled location, publishing completed artifacts without privileged operations through mutable names. Review the installer and existing layouts together. In a disposable host, verify ownership, refusal of unsafe paths, unchanged outside-tree sentinels, and full + incremental restores. |
| A2 · High: guest SSH key authority | [Default overlay](images/default_sandbox_1/sndbx.overlay.json5) sets the exchange mount to `0777`; [image hook](images/default_sandbox_1/app.py) treats a file on it as authority for root SSH keys. The two demo definitions also share SSH state. The embedded timer helper duplicates key-handling logic. | Separate trusted, per-sandbox key provisioning from general data exchange. Specify opt-in, revocation, restart behavior and an upgrade path for existing timers. Test that changes to the exchange mount cannot change authorized keys, trusted updates still work, and two VMs cannot alter each other's credentials. |
| A3 · High: installer defaults and secret storage | [Installer](install.sh) copies [.env.example](.env.example); the sample pairs known credentials with wildcard listeners. The MCP user mapping in [config.json5.example](config.json5.example) has a literal example token independent of the listener token. Installation also applies readable directory modes to logs and sessions. | Design consistent first-run credentials, private file modes and explicit network exposure. Upgrade without overwriting existing secrets. Test clean install and rerun: no distributable example credential authenticates, a newly issued token works end-to-end, and no secret is printed. Until then, set real credentials in **both** MCP locations and restrict listeners before startup. |
| A4 · High: SSH process ownership | [SSHManager](src/webui_server.py), `open`, `close`, `cleanup_dead_forwarders`, `expire_stale`: persistent state records a PID, not process identity; liveness alone does not establish that it is the original forwarder. Plain JSON writes can leave a truncated allocation map. | Centralize ownership verification, bounded termination, reconciliation and atomic state publication. Test manager restart, stale/reused PID, port conflict, corrupt state and expiry using stub processes; never signal an unrelated process or report a released port still in use. |
| A5 · High: image source vs. host authority | [Image manager](src/sandbox.py), `_local_image_id_for_ref`, `_run_host_prepare_script`, `update_configured_image`: a script in an updatable image checkout is executed **on the host** through sudo if host policy permits it. The resolver accepts directories without consistently verifying containment under `images/`. | Separate reviewed host helpers from mutable image code. Share path/identity validation across build, preparation, overlays and backup. Test aliases and legitimate independent checkouts, reject paths outside the allowed root before starting any command. Validate on a disposable install with an explicit narrow helper policy. |
| A6 · Medium: backup integrity and interruption | [BackupManager](src/backup.py), `run_backup`, `_latest_full_timestamp`, `run_backup_async`: metadata can name a deleted base, helper timeout is 120 s vs. 3600 s for direct tar, and cancellation of `to_thread` does not stop tar. The privileged helper uses `--ignore-failed-read`. | Define partial-backup policy, validate the chain against actual artifacts, align timeout/cancellation and lock lifetime, and consolidate repeated cleanup. Test a removed base, helper success without an archive, read failure, slow archive, cancellation/retry and restore of the last good chain. No failed run may advance metadata or overwrite a good snapshot. |
| A7 · Medium: event loop and listener supervision | [Application startup](src/app.py) waits for both readiness events before observing listener tasks. [Tool handlers](src/tools.py) and async Web UI routes call synchronous Docker/subprocess operations on that same loop. A failed bind can strand startup; a slow operation delays unrelated requests and shutdown. | Supervise readiness, exit and cancellation together. Move blocking work off-loop with bounded concurrency and per-sandbox serialization. Test failed bind, delayed Docker and shutdown during startup. The failure must reach the caller, the sibling listener must close, and a lightweight request must finish while a mocked Docker call is still blocked. |
| A8 · Medium: diagnostic retention and payloads | [Log wiper](src/logging_utils.py) reads whole files then rewrites/truncates in place; writers and the MCP rotator do not share its lock. Rotated JSONL is omitted. RPC responses, file content and command text can still contain secrets even after request-token masking. | Define metadata-only vs. opt-in payload logging; coordinate streaming retention and rotation across writers. Test append during wipe, rotation during wipe, multiline entries and large files. New entries must survive exactly once, expired rotated entries must not persist, and ordinary diagnostics must not require sensitive payloads. |
| A9 · Medium: transport limits and output integrity | [MCP HTTP/SSE](src/mcp_server.py) uses unbounded queues indexed by caller-selectable session IDs. [Guest proxy](src/mcp_proxy.py) accepts the first JSON object without matching response IDs and renews the read timeout for every line. [File tools](src/tools.py) still patch a complete file in host memory. | Bound queues, time and bytes; bind streams to their owners, correlate replies and preserve explicit failures. Decide documented file limits and avoid lost concurrent edits. Test duplicate session IDs, disconnect/backpressure, notifications before replies, oversized files and stale patch inputs against fakes. |
| A10 · Medium: dashboard rendering | [Frontend](src/webui/frontend/app.js), `vmButtons`, `sshButtons`, `imageButtons`, `autoStartButton`, `monitorSwitch`: dynamic identifiers are embedded in inline JavaScript attributes. HTML escaping is not JavaScript-string escaping. | Use DOM properties and event listeners rather than building executable attributes. Keep viewer actions visibly read-only. Add browser tests with punctuation-bearing identifiers as plain data; the displayed name and dispatched ID must match and each click must dispatch only its intended action. |

## Verification and handoff

Deliver each row independently with its regression test and update the
owning operator/protocol document. Start with A1–A5. Run the existing
[local suite](TEST.md#4-unit-and-regression-tests) first. Privileged and
Docker/Kata checks need a disposable machine and explicit operator approval.
Record actual results separately from the acceptance criteria above.

This audit did not exercise attacks or run live installers, restart services,
restore archives, audit third-party dependencies, or modify independent image
repositories. The separate historical `[TBD]` in
[proposal_clawvm.md, line 348](proposal_clawvm.md#8-tbd) records image-design
questions and their discussion; it is not an approval to change that proposal.

## Implementation progress and verified results

All ten implementation rows have code and focused unit/static regressions.
The implemented boundaries are:

- A1/A6: root-controlled same-filesystem staging, atomic publication, strict
  read failures, chain validation and cancellable bounded subprocesses.
- A2/A3/A5: authoritative per-sandbox key sets, private generated first-run
  secrets, loopback listeners and reviewed root-owned host helpers only.
- A4: process-start and argv identity checks, bounded owned-process termination
  and atomic private allocation state.
- A7/A8: coordinated listener startup, off-loop serialized manager calls,
  shared retention/rotation locking and metadata-only request logs by default.
- A9/A10: bounded/correlated transports, hash-checked bounded patches and
  data attributes with event listeners instead of inline JavaScript.

Verified on 2026-11-30 in the checkout:

- Python compilation: `venv/bin/python -m py_compile src/*.py
  images/default_sandbox_1/app.py` — pass.
- Focused audit regressions:
  `tests.test_audit_hardening` — 13 pass.
- Full suite: `PYTHONPATH=src venv/bin/python -m unittest discover -s tests -p
  'test_*.py'` — pass, one expected skip, after rerun for this revision.

Not safely run from this session: disposable-host restore and root-helper
ownership/sentinel checks, clean installer/systemd end-to-end checks,
Docker/Kata host-preparation policy checks, VM cross-credential revocation,
browser punctuation-ID interaction tests, and live listener-bind/backpressure
checks. These retain their original acceptance criteria and require an
isolated host/operator approval.
