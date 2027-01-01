# Security and planned control boundary

The optional [fixed Kmic agent](docs/ENGINE_AGENT.md) adds service control after
separate host installation/review. A non-root host process exposes only a private
authenticated Unix socket and four operations on one pinned unit. A distinct
engine control token is required in addition to API authentication. Base
deployment remains management-disabled; no systemd/Docker bus enters the API.
Host installation and acceptance are not performed by this change.

The optional [fan broker](docs/FAN_CONTROLS.md) is a separate root service for
only three reviewed GPU fan channels on the X99 board: IT8620 `it87.2624` fan2
and IT8792 `it87.2656` fan2/fan3. IT8792 `it87.2656` fan1 is the CPU fan and is
never written; the unpopulated IT8620 `it87.2624` fan1 is excluded from control.
HTTP fan changes require both viewer and engine-control credentials; the root
Unix socket uses a distinct IPC secret and strict channel/mode/value/session
validation. No sysfs write access enters the API container. A host watchdog and
temperature/monitoring fallback request Full on all three controlled channels.
The operator-run [fan-to-GPU matching tool](docs/FAN_GPU_MATCHING.md) uses the
same broker IPC to re-measure and apply the per-channel GPU UUID mapping; it
never writes the CPU fan. Host acceptance and installation remain explicit
operator steps; all other fan channels remain read-only.

The [measured-history importer](docs/MEASURED_HISTORY.md) is a local operator command, not a web upload/execute endpoint. Its strict bounded schema and converter reject ambiguous, inconsistent and non-finite evidence, strip paths/argv/content/credentials, recompute summaries and append only terminal records. These are operator assertions identified by hashes, not authenticated hardware attestations. The API reads a separately published native snapshot through an optional read-only mount, with no source-database write access. All existing bearer authentication and disabled management routes remain in force. No runner is enabled and no driver, power or boot service is changed by import/publish. The unpatched picomatch advisory remains in the raw audit report. A proposed exception accepts only its exact development-only version chain until 2026-11-25T00:00:00Z; new high/critical advisories, version/path changes, production exposure or expiry fail. The independent production audit remains strict at the high-severity threshold. Review this explicit risk acceptance before merging.

All `/api/*` routes require a randomly generated bearer token (at least 32 characters). `/healthz` and static UI assets are public. Authentication uses constant-time comparison; no browser cookies or CORS are enabled. Token stays only in React memory and clears on reload/disconnect. API responses disable caching. Never put credentials in URLs, source control, browser storage or frontend build variables. Rotate the token file and recreate the container; open tabs must reconnect with the new token.

The requested http://192.168.0.188:3000 endpoint is for a trusted isolated LAN only. HTTP does not encrypt credentials or history. Use the SSH tunnel or an HTTPS gateway described in INSTALL for untrusted networks. There is no internet exposure configured. Authentication is mandatory even on the LAN. A shared token currently permits history writes as well as reads; it has no host management capability. Rate limiting, individual users and roles are future work.

## Phase 1 boundary

In the base deployment the typed control route returns 403 even if LAB_ENABLE_CONTROLS is set. No native process starts on app boot, and no downloads, shell interpretation, arbitrary command/executable/URL/unit/preset input, Docker socket, sudo or host service bus mount exists. Base telemetry subprocesses use fixed argument arrays for read-only nvidia-smi and service status. The separately installed optional agent above is the only new service-control path. Native services remain outside Docker; Netdata and SSH are independent.

Container runs UID 10001 with no capabilities, no-new-privileges, read-only root and writable data/tmp only. Host proc read-only mount and optional NVIDIA utility devices expose host metadata, so a compromised container remains a risk; this is not a sandbox for untrusted code. Container secret files are local bind mounts, not an encrypted secret vault. Trusted local accounts/filesystems required; inventory symlink avoidance is not protection against concurrent malicious path replacement.

## Fixture job permissions and isolation

Phase 2 adds only deterministic fixture jobs. All reads require the existing LAB_API_TOKEN bearer credential; the legacy manual benchmark write permission remains unchanged. Fixture submission/cancellation additionally require a separate X-Lab-Job-Token header matching LAB_JOB_TOKEN (or its file). Fixtures must be explicitly enabled and startup rejects a job token shorter than 32 characters or equal to the viewer token. Both credentials are tab-memory-only; jobs, events, exports and logs exclude them. HTTP still exposes both to network observers: use the trusted isolated LAN or an encrypted tunnel/HTTPS.

Job payloads accept only two fixed synthetic preset IDs and bounded trial/warmup/timeout settings. No browser-supplied engine path, model path, command, URL, prompt, plugin or shell flag is accepted. Twenty pending/running jobs are allowed per database; list/detail sizes are bounded. UUID idempotency keys prevent duplicate submissions on retry; reusing a key with a different payload returns 409. Queue admission and state transitions use SQLite transactions; cancellation/completion races cannot commit a successful summary after a committed cancellation request. Events identify a shared job capability, not individual users, and are not tamper-proof against local DB writers.

The API never runs jobs. A separately started worker holds an OS lock on the same local volume as SQLite; only one worker can run per database. The provided opt-in Compose worker has no network, GPU, model mount, host proc mount, secrets or published port, runs UID 10001 with dropped capabilities and a read-only root. It can only generate fixture data and write the shared database. This remains trusted software with DB write access, not an untrusted-code sandbox. Use a local filesystem; network volumes and bypassing the provided lock are unsupported. Native engine/model controls stay disabled regardless of fixture settings.

Worker deadlines/cancellation are cooperative between short bounded fixture steps. SIGTERM marks an active fixture interrupted; after a hard crash the next exclusive worker marks orphaned running jobs interrupted and preserves partial samples. Queued jobs remain queued; interrupted work is never replayed automatically. A request may already be queued when a browser times out/disconnects; retry the same request ID or inspect history before submitting anew. Browser reload clears its pending retry ID and credentials.

## Proposed narrow control layer (not implemented)

The optional [native microbenchmark CLI](docs/NATIVE_RUNNER.md) implements a narrower local-administrator operation, separate from this proposed remote layer. It has no listener or web execution permission. Three opt-in gates, trusted administrator manifests, artifact hashes, fixed argv/environment, resource preflight, per-user worker exclusion and attested bounded systemd units apply. Unconfirmed cleanup blocks the queue. The API opens only an explicitly configured separate history database read-only; native submission/cancellation always return 403. No native executable is launched by API startup. Host acceptance must verify cgroups/user-namespace policy before enabling real jobs. Cooperative GPU preflight cannot exclude unrelated tools/accounts. The detailed guide documents filesystem trust and measurement limits.

Before adding controls, verify actual Kmic/PXA/qr0n sources, licenses, binaries, launch commands and existing process ownership. Keep the web API unprivileged and separate from a dedicated native host agent. The host agent accepts a versioned schema over a local Unix socket with restrictive permissions; no LAN listener. A per-operation capability and authenticated, authorized administrator request are mandatory; do not reuse a read-only viewer credential.

Allow only a finite set of operations (start/stop, load/unload) against administrator-authored engine IDs, fixed service units and immutable preset/model IDs. Resolve IDs server-side to verified absolute paths; never accept shell strings, arbitrary flags, paths, service names or URLs. Use a single job queue, durable audit intent/outcomes, timeouts, idempotency and observed completion. Enforce GPU ownership/memory preflight, mutually exclusive engine scheduling and cancellation semantics. Require explicit user confirmation before interrupting active inference. Audit authenticated actor, preset hash, request ID and result, without credentials or prompts.

Ship only after HTTPS or a protected tunnel, separated read/control permissions, replay/CSRF review, credential rotation, audit integrity, host agent permission isolation and negative security tests are in place. Model downloads need a separate license/provenance and integrity design. No general shell endpoint at any phase.

Report suspected vulnerabilities privately to the repository owner through their published contact. Do not post secrets, private filesystem paths or working exploits in public issues.

## Administrator-started system transport

The optional `lab.admin_cli` is a manually invoked root controller, not a web service or permission broker. It requires isolated Python and a sealed root-owned runtime/dependency tree, registry, artifact paths and private database/identity marker. Root explicitly chooses the existing non-root payload account. No sudo/polkit grant, AppArmor exception, global sysctl, daemon or auto-start unit is supplied. The browser token cannot reach this code path; Compose remains unprivileged and management-disabled.

The controller's trusted computing base includes its administrator-installed Python/dependencies and fixed OS systemctl/systemd-run/nvidia-smi tools. Each native payload receives an empty capability bounding set and non-root User/Group, a fixed allowlisted environment and argv, isolated Python guard, per-unit resource/runtime limits and effective kernel checks. The group-readable gate is atomically published by root in a directory the payload cannot write. Root-owned durable intent is committed before launch; recovery refuses unknown units, confirms cleanup and marks interrupted jobs without replay. See [ADMIN_WORKER.md](docs/ADMIN_WORKER.md) for prerequisites, operational exclusions and host acceptance still required.
