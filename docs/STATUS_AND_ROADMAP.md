# sndbx — Status, Known Issues and Roadmap

> Companion to the [specification](../SPEC.md). This established path retains
> the status and verification record. Open tasks and design decisions now
> live in [ROADMAP.md](../ROADMAP.md); audit assignments in [proposal_1.md](../proposal_1.md).

---

## 1. Implemented and verified

A short list, so an agent can tell quickly what it may rely on.

| Area | State |
|---|---|
| Docker + Kata sandbox lifecycle (create/start/stop/restart/recreate) | Implemented, unit-tested. |
| `docker diff` guard on recreate | Implemented, unit-tested. |
| `persistent: false` disposes of the container on stop | Implemented, unit-tested. |
| Local image build / rebuild / update / full-update with Git guards | Implemented, unit-tested. |
| Image hook protocol (`on_system_start`) | Implemented, exercised by every image. |
| Runtime contract (environment, companion services, capability hook, readiness probes) | Implemented, unit-tested. |
| MCP HTTP server: streamable HTTP + legacy SSE, token auth, envid routing | Implemented. |
| MCP tools: `execute_command`, `read_file`, `write_file`, `patch_file`, `sandbox_status`, `sandbox_start`, `sandbox_stop` | Implemented; the file tools are shell-free. |
| `mcp_proxy_call`: real TCP/JSONL proxy to VM-side MCP backends | Implemented, unit-tested against a fake backend. |
| Web UI: login, dashboard, sandbox actions, SSH pool, console, system log | Implemented. |
| Console restricted to sessions with `permissions: ["all"]` | Implemented. |
| Console works without the CDN (vendored xterm.js fallback) | Implemented. |
| Settings editor over aiset: root + all overlays, schema validation, revision-checked writes, live logging and auto-start | Implemented, 29 settings tests. |
| Overlay discovery and merge with root-wins semantics | Implemented, unit-tested. |
| Per-VM monitoring with guest probe, thresholds and history | Implemented, 23 tests. |
| Per-VM incremental backup scheduler with the privileged root helper | Implemented; the archive-type decision now honours the run time (all 44 backup tests pass). |
| SSH forwarder session TTL | Implemented, unit-tested. |
| Centralized per-tag logging with `all.log`, timezone support and an MCP request log | Implemented. |
| Age-based log wiping and a size cap on the MCP request log | Implemented, unit-tested. |
| Kata runtime path discovery from `daemon.json` | Implemented, unit-tested. |
| Host installers (`install_prerequisites.sh`, `install.sh`, uninstall) | Implemented; the recorded defects are fixed (§9 of `HOST_OPERATIONS.md`). |
| Parallel `kata-acl` runtime, migration and canaries | Implemented and documented in [commands.md](../commands.md). |

---

## 2. Declared but not implemented

Configuration keys that exist in the schema and are read by the code, but
whose promised behaviour does not exist. An agent must not assume these work.
The last column links each key to its task in §5 or records the decision not
to build it.

| Key | Promise | Reality | Task / decision |
|---|---|---|---|
| `network_traffic_max` | Per-VM traffic quota | Config-only placeholder. No accounting, no enforcement. The descriptor says so explicitly. | **T13** — needs a cgroup or nftables accounting layer; no demand yet. |
| `disk_max` | Writable-layer size cap | Passed as `--storage-opt size=`; silently dropped when the storage driver rejects it. Under Kata/VirtioFS the quota is generally not enforceable. | **T10** — blocked on Kata/VirtioFS support. |
| `mcp.items[]` | Multi-backend support | Reserved, empty, unused. | **No task.** Reserved for a second MCP backend; the single built-in backend does not need it. |
| `webui.auth.mode` | Multiple auth modes | Only `"login"` is implemented. | **T14** — a second mode (for example token or OIDC) needs a design first. |
| `webui.auth.users[].permissions` | Fine-grained permissions | Only `"all"` (full access) and "anything else" (read-only viewer) are distinguished. There is no per-tool policy engine. | **T6** — the policy engine for MCP tokens and the Web UI share the same model. |
| `envids` lifecycle | Create/revoke envids dynamically | Static entries only. Revocation = edit the config and restart. | **T7** — needs an API and a state store. |

The following keys used to be in this list and are now implemented:
`logging.wipe_period` / `wipe_max_age` / `mcp_request_log_max_mb`,
`persistent`, `ssh.session_ttl`, `mcp_bindings` and `mcp_proxy_call`.

## 3. Features from the original design that were never built

The original design included ambitions that the code does not implement. Listed so
that nobody re-discovers them by reading the old document. The last column
links each feature to its task in §5 or records why it will not be built.

| Feature | Status | Note | Task / decision |
|---|---|---|---|
| Per-tool ACL matrix (`permissions: ["all"]` plus per-tool restrictions) | Not built | The MCP authorization model is "valid token + envid in the user's list". | **T6** |
| `request_ssh_access` / `release_ssh_access` MCP tools | Not built | SSH is a Web UI action, not an MCP tool. | **T12** |
| Dynamic envid creation ("create a new instance on demand") | Not built | — | **T7** |
| `network.internet` / `network.local` iptables control | Not built | Networking is plain Docker NAT. | **T9** |
| Files tab (browse/download the shared directory) | Not built | The Web UI has Dashboard, Settings, Console and MCP-test tabs. | **T8** |
| Console tunneled through MCP | Not built | The console uses a dedicated WebSocket PTY bridge. | **Will not be built.** A full interactive terminal cannot be expressed as a request/response MCP tool. |
| `firecracker` as the mandatory VMM | Optional | The shipped Kata configuration uses QEMU; Kata also bundles Firecracker. | **No task.** Firecracker stays optional; switching the VMM is a Kata configuration change. |
| Multi-host / multi-instance management | Out of scope | One manager per host. | **Out of scope.** The `instance` field is a label, not an isolation mechanism. |
| Sandboxed "users" inside the guest | Not built | Guests run as root (or a single application user). | **Will not be built.** Guest-side user management belongs to the image, not to the manager. |

---

## 4. Known defects

All application and host-tooling defects recorded here have been fixed. The
table is kept as a record of what was wrong and what replaced it.

### 4.1 Application defects

| # | Former defect | Fix |
|---|---|---|
| A1 | `POST /api/runtime/kata/repair` always failed with HTTP 500. `WebUIServer._repair_kata_runtime` was defined inside `_containers_view` after its `return` statement, so it was never bound to the class; the dead code below it referenced undefined names. | The method was moved into the class body and the unreachable block was deleted. A test asserts the endpoint answers. |
| A2 | The MCP test tab was not initialized after a manual login: `initMCPTest()` was called only from the boot IIFE. | `onLogin()` now calls it too. |
| A3 | The auto-start tooltip named the retired `data/sandbox_startup_overrides.json`. | It now names the root `config.json5`, which is where the value is stored. |
| A4 | The console depended on a CDN: `xterm@5.3.0` and `@xterm/addon-fit@0.10.0` were loaded from `cdn.jsdelivr.net`. | The assets are vendored in `src/webui/frontend/vendor/` and the frontend falls back to them when the CDN is unreachable. |
| A5 | Tool paths were not shell-escaped: `read_file`, `write_file` and `patch_file` interpolated the path into a shell command. | The file tools now use `docker exec -i` with an argument vector; the path is never shell text. |
| A6 | `patch_file` interpolated the search and replace text into a `python3 -c` command line. | The patch travels over stdin and the script is a constant. |
| A7 | The `mcp_requests.jsonl` log was never rotated and reached ~88 MB. | `logging.mcp_request_log_max_mb` (default 64) rotates it; the age-based wipe also applies. |
| A8 | The MCP server's `tools/list` does not require a token, but `tools/call` does. | Intentional and unchanged: tool discovery is not an authentication boundary. |
| A9 | The console WebSocket authenticated the cookie but did not check the permissions. | A session without `permissions: ["all"]` is refused with close code `4001`. |
| A10 | `install.sh` created the Docker network `sndbx-net`, which no source file references. | The network is no longer created. |

### 4.2 Test-suite baseline

At the October 2026 verification: **196 tests, 1 skip** (the parity test skips when the live
root is trimmed, which is covered by `test_settings_migration`).

The three `test_backup` failures that used to reproduce at `HEAD` are gone.
Their cause was `_decide_archive_type()` computing `now = datetime.now()` and
ignoring the `now=` override that `run_backup()` accepts, so an archive dated
in the past always looked older than `full_every` intervals and every later
run produced a *full* archive. The decision now uses the run's reference time.

### 4.3 Host tooling defects

All recorded defects are fixed; see
[`HOST_OPERATIONS.md` §9](HOST_OPERATIONS.md#9-known-defects-in-the-host-tooling).

### 4.4 Documentation drift

| Document | Problem |
|---|---|
| `SPEC.md` | The rewrite formerly named `SPEC_NEW.md` is now the protected baseline. Its preamble and repository tree still use the former name. The pre-aiset, two-file design is historical. |
| Specification amendments | The two historical corrections concerned configuration locations and the settings tab. They are reflected in the rewrite; there is no tracked `SPEC_.md` today. |
| `README.md` | Accurate for installation and operation. Its "Next Steps" section was replaced by "Current Feature Set", which lists the current features and the remaining roadmap. |
| [MVP delivery record](mvp/IMPLEMENTATION_LOG.md), [original walkthrough](../GETTING_STARTED.md) | Describe the MVP. Retained as history, not current installation instructions. |
| `.env.example` | Reconciles with the configuration template: the dead `VM_ID`, `VM_SSH_USER`, `VM_SSH_PORT_RANGE_START` and `VM_SSH_PORT_RANGE_END` are gone, and `SNDBX_INSTANCE`, `LOG_TIMEZONE` and the log-management variables are declared. |

### 4.5 Where the other finding records live

The [roadmap](../ROADMAP.md) is the task registry. Read it alongside these
finding records:

| Record | Owns |
|---|---|
| [Specification §7.3](../SPEC.md#73-decisions-that-were-not-implemented-the-same-way) | Differences from the original design. §2 and §3 of this document cover their task status. |
| [`HOST_OPERATIONS.md` §9](HOST_OPERATIONS.md#9-known-defects-in-the-host-tooling) | The twelve host-tooling defects and their fixes. |
| [`IMAGES.md` §7.2](IMAGES.md#72-common-pitfalls) | The failure modes of a new image and how to avoid them. |
| [`proposal_monitoring.md` §14](../proposal_monitoring.md) | The monitoring design. Its deliberate deferrals are tracked here as **T15**, **T16**, **T17** and **T10**. |
| [`proposal_aiset_integration.md`](../proposal_aiset_integration.md) | The settings design. Its phase markers are historical; the phase status is in `execution_aiset_integration.md` §1. |
| [`execution_aiset_integration.md`](../execution_aiset_integration.md) | The settings delivery log, including the live rollout and the resolved deviations. |
| [`proposal_backup.md`](../proposal_backup.md) | The backup design. Its two follow-up sections are historical records of delivered work. |
| `images/clawvm/proposal_vmupdate1.md` | Owned by the `clawvm` image repository. Its open decisions are tracked here as **T18**. |
| `images/langvm/proposal_langvm_update.md` | Owned by the `langvm` image repository. Its deferrals are tracked there, not here. |

**Rule for the registry.** Keep open work traceable from the roadmap: use a
task ID, a link to a scoped proposal with its own assignments, or an explicit
decision not to implement it. Do not duplicate proposal checklists here.

**Historical registry.** The October roadmap distinguishes three kinds of item:

1. **Work** — a task with an id (**T1**–**T18**) in §5.
2. **A decision still to be made** — a question with an id (**D1**–**D4**) in
   §"Open design questions". These are not work items; they await a choice.
3. **A deliberate omission** — a row in §"Not planned".

Anything that is neither working, undecided, nor deliberately dropped is not
open. The sources that feed this registry are indexed in §4.5; a sweep of
them must not surface an item that is missing here.

---

## 5. Open tasks, by priority

See [roadmap §5](../ROADMAP.md#5-open-tasks-by-priority) for T1–T18, D1–D4
and the deliberate omissions. The [audit proposal](../proposal_1.md) contains
the follow-up engineering assignments and acceptance checks.

## 6. Planned directions

See [roadmap §6](../ROADMAP.md#6-planned-directions).

---

## 7. How to verify the current state

```bash
# Unit and regression suite
PYTHONPATH=src venv/bin/python -m unittest discover -s tests -p 'test_*.py' -v

# Static check
venv/bin/python -m py_compile src/*.py

# Configuration loads
PYTHONPATH=src venv/bin/python -c "from config import load_config; c=load_config(); print(c['config']['title'], len(c['config']['sandboxes']['items']))"

# Service health
systemctl --user is-active sndbx
journalctl --user -u sndbx -n 100 --no-pager

# MCP
./test_mcp.sh http://127.0.0.1:30081 test-token-123456789 default-env-token

# Web UI
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:30080/api/auth/me   # 401 expected
```

The manual protocols — monitoring, browser settings acceptance, backup smoke
and restore, Docker/Kata smoke, service smoke, Web UI smoke, MCP smoke and a
selected-sandbox smoke test — are in `TEST.md`.

**Safety rule for testing.** Never run Recreate, Build, Update, Full update or
a restore against a production image as part of a test. Recreate destroys the
writable layer; the image-update path rewrites the image source.
