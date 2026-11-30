# sndbx roadmap

These are deferred directions, not authorization to implement them.
Section numbers and task IDs are retained for references from the
[status record](docs/STATUS_AND_ROADMAP.md). The [audit proposal](proposal_1.md)
owns the new hardening work; the historical T and D identifiers are unchanged.

## 5. Open tasks, by priority

Every task has an id. The ids are referenced from §2 and §3 so that no finding
is left without a task or an explicit decision.

### P0 — correctness and safety

The previous P0 round closed on 2026-10-23. See [proposal_1.md](proposal_1.md)
for the subsequent high-priority backup, SSH and host control findings.

### P1 — completeness

| Id | Task | Notes |
|---|---|---|
| T1 | Vendor the remaining third-party frontend assets, or move the whole frontend to a bundler. | Only xterm.js is vendored so far; the rest of the UI has no external dependencies. |
| T2 | Extend `uninstall.sh` to remove the `kata-acl` runtime and the `aiset` submodule. | Both are host-level or VCS-level state; the removal needs an explicit confirmation. |
| T3 | Add a live check for `mcp_proxy_call` against the `mcp_toolbox_1` image. | The proxy is unit-tested against a fake backend; the toolbox sandbox is stopped in the reference installation, so the live path was not exercised. |
| T4 | Clean up the inherited `aibusiness` compose file. | `images/aibusiness/docker-compose.yml` still names `image: langvm:latest` and `container_name: langvm-app`. Owned by the image repository, not by the root repository. |
| T5 | Give the `denis_obsidian_assistant` fork a clean history path. | It still points at the `clawvm` upstream and carries uncommitted local customizations. It must never be committed or pushed as-is; the local changes are intentional. |

### P2 — product

| Id | Task | Notes |
|---|---|---|
| T6 | Per-tool authorization. | The MCP server has the token, the envid and the tool name at the moment of dispatch (`src/mcp_server.py:425-433`) — that is exactly where a policy hook belongs. `webui.auth.users[].permissions` would need to be mirrored into `users.items[].permissions` or read from a separate policy document. |
| T7 | Dynamic envid creation and revocation. | Requires an API and a state store; the envid map is currently static configuration. |
| T8 | Files tab for the shared directory. | The old SPEC suggested reusing an existing component rather than building one. |
| T9 | Per-VM network policy (`network.internet`, `network.local`). | Host-side iptables rules keyed by the sandbox id; the container's IP is already discoverable (`get_container_ip`). |
| T10 | Per-VM disk quota enforcement. | Requires a Kata configuration that supports it; the current VirtioFS profile does not expose a reliable per-VM percentage. |
| T11 | Frontend tests. | The suite is entirely Python. `tests/test_settings_styles.py` only checks asset order, CSS scoping and DOM ids. |
| T12 | MCP tools to open and close SSH access. | The port pool exists and is now TTL-bounded, but it is only reachable from the Web UI. Exposing it as MCP tools would let an agent claim a sandbox directly. |
| T13 | Per-VM traffic accounting (`network_traffic_max`). | Needs a cgroup or nftables accounting layer that reports per-sandbox usage. Until then the key stays a documented placeholder; it must not be read as a quota. |
| T14 | Additional Web UI auth modes (`webui.auth.mode`). | Only `"login"` works. A second mode (token, OIDC, reverse-proxy headers) needs a design and a principal mapping first. |
| T15 | Always-on server sampler with persistent metric history. | Deferred by `proposal_monitoring.md` §14. Today metrics exist only while a Web UI user has switched monitoring on, and the 120-sample history is lost on restart. Needs a background sampler and a store. |
| T16 | Configurable monitoring thresholds. | Deferred by `proposal_monitoring.md` §14. The thresholds are hard-coded constants in `src/monitoring.py`. |
| T17 | Browser notifications for monitoring alerts. | Deferred by `proposal_monitoring.md` §14. |
| T18 | Resolve the OpenClaw native-service decisions. | `images/clawvm/proposal_vmupdate1.md` §11 lists seven open decisions (systemd delegation, user-manager-only arrangement, native update ownership, the conventional VM backend, read-only root, guest-local database state, acceptable host changes). The document is owned by the `clawvm` image repository; the root repository only tracks the outcome. |

### Open design questions (awaiting a decision)

These are not work items but decisions that are still open. Each one is
referenced from the "Planned directions" section that raises it.

| Id | Question | Raised by | Notes |
|---|---|---|---|
| D1 | How to version the *interface* between an image and sndbx — the hook contract and the runtime contract — so that a newer image can rely on a newer sndbx and vice versa. | §6.2 | Today the contracts are implicit in `src/sandbox.py` and in each `app.py`. |
| D2 | Whether `mcp_bindings` should become the standard way for an image to expose its own MCP tools to the host. | §6.2 | `mcp_toolbox_1` is the only image that uses it today. |
| D3 | Whether sndbx should keep supporting host ACL semantics at all, or move to a model where guest-owned files never need host ACLs — for example by owning the data directory through a dedicated host user with a fixed uid. | §6.4 | The `posix-acl-compat` profile and the per-container annotation are the current answer. |
| D4 | Whether the `aiset` library should gain the two capabilities sndbx needs from it: an MCP adapter and a lifecycle-hook dispatcher. | §6.1 | Both are known gaps in `aiset` itself, not in sndbx. `aiset` is a pinned submodule, so the work happens upstream. |

### Not planned

Recorded so that the absence is a decision rather than an oversight.

| Item | Decision |
|---|---|
| Tunneling the console through MCP | A full interactive terminal cannot be expressed as a request/response MCP tool. The console keeps its own WebSocket. |
| Multi-host or multi-instance management | Out of scope: one manager per host. `instance` is a label, not an isolation mechanism. |
| Guest-side user management | Belongs to the image, not to the manager. Guests run as root or as a single application user. |
| Making Firecracker the mandatory VMM | Firecracker stays optional. Switching the VMM is a Kata configuration change, not a manager feature. |
| `mcp.items[]` multi-backend support | Reserved for a second MCP backend. The single built-in backend does not need it. |
| A `SNDBX_SETTINGS_BACKEND=legacy\|aiset` switch | The dual-backend flag was planned in `proposal_aiset_integration.md` and never built. The decision was to cut over to aiset directly; the legacy loader was removed. A fallback switch would reintroduce the dead path. |
| Merging specification amendments | The former rewrite incorporated the two historical corrections concerning configuration locations and the settings tab. Today's `SPEC.md` is the protected baseline. Consolidation of future approved amendments belongs to the maintainer, not an agent. |
| Managed per-run workspace/artifact volumes, an asynchronous job/event bridge, egress profiles, ingress allow-lists and platform-wide secret storage | Deferred by `proposal_langvm_update.md` §"Explicitly Deferred". That document belongs to the `langvm` image repository, so the items are tracked there and not in this registry. |
| Per-VM disk quotas in the monitoring view | **T10** — the disk quota itself. The monitoring display of it is part of the same work. |

---

## 6. Planned directions

These are the directions the project has been moving in. They are recorded so
that a new contributor understands the intent, not to commit anyone to a date.

### 6.1 Settings as a first-class, shared subsystem

The move to `aiset` was the biggest structural change: the configuration
stopped being a hand-rolled JSON5 blob with a bespoke loader and became a
schema-validated, revision-checked, source-preserving document set shared with
aidir and other projects in the family.

The intended direction:

- keep the descriptor as the single source of truth for configuration shape;
- keep the root/overlay split, because it makes image repositories portable;
- extend `aiset` with capabilities sndbx needs (the MCP adapter and the
  lifecycle-hook dispatcher are the two known gaps in `aiset` itself) — **D4**;
- treat the Settings tab as the only configuration editor — no second path.

### 6.2 Images as independent, versioned products

The image directories are deliberately separate Git repositories. The
intended direction is that an image can be released on its own cadence, that
`sndbx` consumes it through the `full_update` path, and that the overlay is
the contract between the image and the host.

Open design questions, registered in §5 as **D1** and **D2**:

- How to version the *interface* between an image and sndbx (the hook
  contract, the runtime contract) so that a newer image can rely on a newer
  sndbx. — **D1**
- Whether `mcp_bindings` should become the standard way to expose an image's
  own MCP tools to the host. — **D2**

### 6.3 Observability

Monitoring exists but is deliberately minimal: no background sampler, no
persistence, no notifications. The likely direction is opt-in alerting on
top of the existing thresholds, plus a decision about persistence (the
current 120-sample in-memory history is lost on restart).

The `mcp_requests.jsonl` volume and the missing log wipe were the immediate
operational problems; both are now addressed — the request log has a size cap
and an age-based rotation, and the log files are wiped on a configurable
period. The remaining question is whether the per-VM metrics should be
persisted; that is **T15**.

### 6.4 Isolation depth

The ACL work (`kata-acl`, the canaries) established that POSIX ACLs do not
propagate through VirtioFS when submounts are announced. The
`posix-acl-compat` profile and the per-container annotation are the current
answer. The longer-term question is whether sndbx should keep supporting
host ACL semantics at all, or move to a model where guest-owned files never
need host ACLs — for example by owning the data directory through a
dedicated host user with a fixed uid. Registered as **D3**.

### 6.5 Multi-agent integration

sndbx is designed to be driven by aidir and to host OpenClaw instances. The
`envid` abstraction is the seam. The open question is whether the isolation
boundary should move up: an agent that can `rm -rf` its own sandbox is
contained, but an agent that can reach the *manager* API can start other
sandboxes. A policy layer that limits which sandboxes a given token can
*manage* (not merely *use*) would close that gap — it is the same work as
**T6** in the P2 list.
