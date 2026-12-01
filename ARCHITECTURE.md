# sndbx architecture

## Project file structure

- `src/app.py` assembles the host manager. `src/sandbox.py` owns Docker
  lifecycle operations; `src/settings/` adapts the pinned `aiset/` submodule.
- `src/mcp_server.py`, `src/tools.py` and `src/mcp_proxy.py` implement the MCP
  transport, tool dispatch and guest-backend client respectively.
- `src/webui_server.py` serves the browser assets in `src/webui/frontend/`,
  the dashboard API, sessions, SSH reservations and the console.
- `src/monitoring.py`, `src/backup.py` and `src/logging_utils.py` own metrics,
  archive scheduling and host diagnostics. Root shell scripts provision the
  host; `images/` contains Docker build contexts, hooks and overlays.
- `tests/` contains local regressions. See [TEST.md](TEST.md) before running
  any host or VM integration checks.

## Logical component structure

One host process runs an aiohttp MCP listener and a FastAPI/uvicorn Web UI.
Both use the same `DockerSandboxManager` and effective configuration. MCP
dispatch resolves a token and `envid` before a tool reaches Docker. Dashboard
routes call the manager directly; the Web UI's MCP test client instead uses
HTTP. Blocking manager operations run off the event loop and are serialized
per sandbox. Listener startup observes readiness and early listener failure
together, so a bind failure closes its sibling. The console bridges a
WebSocket to a PTY attached to `docker exec`.
The mounted aiset ASGI app translates a Web UI session into a settings principal.

Docker builds images and manages containers; the configured Kata runtime
supplies the guest kernel boundary. The image hook runs **inside** the guest;
reviewed host preparation helpers run **outside** it only after root ownership
and containment checks. Mutable image code is never sudo authority. Files
shared by a bind mount cross that boundary by design. SSH forwarding uses a separate host
`socat` process. Privileged backup, when installed, uses a separately
provisioned root helper, not the Web UI or the guest hook.

## Data structures and data flows

| Input | Processing and destination |
|---|---|
| Root JSON5, descriptor/types, `.env`, image overlays | `SettingsRuntime` registers and validates documents, resolves placeholders and merges a runtime dict. Root overrides win; root arrays replace overlay arrays. Settings edits use revision-checked source writes; only selected changes apply live. |
| JSON-RPC envelope | HTTP/SSE transport → token and `envid` → configured sandbox → handler → Docker or a published guest backend → JSON-RPC result. Guest MCP calls use a distinct TCP/JSONL handshake. |
| Web UI session cookie | The token digest identifies an expiring file in `sessions/`. SSH allocations persist separately in `data/ssh_allocations.json`; neither store is a configuration overlay. |
| Monitor request | Docker stats, guest probes and host readings become per-sandbox samples and a bounded in-memory history; the browser renders the result. |
| Scheduled backup | Inherited global/image/root VM settings select a destination and schedule. The default backend produces incremental GNU tar chains. Portable mode cold-stops one VM and uses an isolated read-only reader to archive its whole image plus approved external mounts; sndbx verifies, stages and atomically publishes. Dashboard status exposes source/archive sizes and space warnings. |
| Diagnostic retention | Log, request-log and rotation operations share one lock. Wiping streams retained entries, preserves open inodes and also expires rotated JSONL files. MCP payload recording is opt-in; metadata is the default. |

For detailed contracts see [Interfaces](docs/INTERFACES.md),
[Images](docs/IMAGES.md) and [Host operations](docs/HOST_OPERATIONS.md).
The [specification](SPEC.md) owns requirements; the [roadmap](ROADMAP.md)
and [audit proposal](proposal_1.md) describe unimplemented work.
