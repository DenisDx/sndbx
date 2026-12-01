# sndbx document catalog

## Requirements and current documentation

| Document | What it owns |
|---|---|
| `AGENTS.md` | Local agent workflow; read-only, not distributed in Git. Where present, `local_` document replacements inherit the original's role and restrictions. |
| [SPEC.md](SPEC.md) | Protected baseline specification: purpose, domain model, contracts, configuration and engineering decisions. Its introductory `SPEC_NEW.md` self-reference is historical, not a second specification. No tracked `SPEC_.md` amendment exists. |
| [README.md](README.md) | Supported installation, configuration, startup and usage. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Where the implementation lives, how components interact and where data goes. |
| [TEST.md](TEST.md) | Repeatable checks, prerequisites, expected results and production safety limits. |
| [commands.md](commands.md) | Host commands, prerequisites and canary results for the parallel Kata ACL runtime. |
| [MCP_USAGE.md](MCP_USAGE.md) | Client examples for the host MCP server and direct connections to guest backends. |
| [Default image SSH guide](images/default_sandbox_1/README.md) ([Russian](images/default_sandbox_1/README.ru.md)) | Key synchronization, shared mounts, trust requirements and diagnostics. |

### Specification companions

These established paths are referenced by the protected baseline.

| Document | What it owns |
|---|---|
| [Images](docs/IMAGES.md) | Image layout, hook and runtime contracts, persistent data and the image catalog. |
| [Interfaces](docs/INTERFACES.md) | MCP HTTP/SSE, Web UI REST/WebSocket, settings ASGI and host/guest protocols. |
| [Host operations](docs/HOST_OPERATIONS.md) | Installers, service units, aiset provisioning, Kata runtimes, the backup helper and host state. |
| [Status and historical findings](docs/STATUS_AND_ROADMAP.md) | Delivered features, known gaps, past fixes, verification pointers and links to the current roadmap. |

## Planning, delivery and history

| Document | What it owns |
|---|---|
| [ROADMAP.md](ROADMAP.md) | Outstanding T1–T18, open decisions D1–D4, deliberate omissions and proposed directions; not implementation approval. |
| [proposal_1.md](proposal_1.md) | Coding assignments from the current audit, with evidence, constraints and acceptance checks. |
| [Settings design](proposal_aiset_integration.md) / [delivery record](execution_aiset_integration.md) | Descriptor, root/overlay model, runtime and Web UI design; separately, rollout phases, deviations, commands and verification. The established delivery-log path is referenced by the baseline and the completed proposal. |
| [Backups](proposal_backup.md) / [monitoring](proposal_monitoring.md) | Per-VM backup and runtime monitoring designs and delivery notes. |
| [Built-in backup controls](proposal_backup_v2.md) | Follow-up proposal for inherited schedules and destinations, storage warnings, and portable VM restore. |
| [ClawVM](proposal_clawvm.md) / [LangVM](proposal_langvm_update.md) | VM-specific design and update plans. |
| [Kata update](proposal_update_2.md) | Earlier grouped host-runtime changes. |
| [MVP delivery record](docs/mvp/IMPLEMENTATION_LOG.md) / [original walkthrough](GETTING_STARTED.md) | Historical first delivery and first-run examples. Use the main README for current operations. |
| `memory/context.md` / `memory/history.md` | Local shared current knowledge / append-only outcomes. Not specifications; not distributed in Git. |

`config.descriptor.json5` and `config.types.json5` define the configuration
schema and its type templates. `scripts/migrate_sandbox_overlays.py` is the
one-time overlay and auto-start migration. The `aiset/` submodule has its own
documentation. The root owns the two bundled images; independent checkouts
under `images/` own their READMEs, commands, tests, proposals and catalogs.
The [vendored asset notice](src/webui/frontend/vendor/README.md) records the
terminal libraries' provenance.
