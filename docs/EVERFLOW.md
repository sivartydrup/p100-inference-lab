# Everflow music generation (ACE-Step 3.5B)

**Everflow Music Generator (ACE-Step)** is a fixed systemd user profile for
the Everflow generation service on the P100 host. Its engine ID is `everflow`,
its user unit is `p100-lab-everflow.service`, and it listens on
`0.0.0.0:8080` (`/health` open; `/v1/*` bearer-token authenticated).

The service runs two worker processes (one per P100) using ACE-Step 3.5B in
float16 at 27 inference steps. Both cards hold about 8.5 GiB while loaded, so
it is mutually exclusive with the other GPU engine profiles. Start it from
**Engine services** in the dashboard after stopping any active peer engine and
waiting for both cards to be idle. Readiness becomes **Ready** once both
workers have loaded weights (about 20 seconds) and `/v1/models` reports
`everflow-ace-step`.

## Host layout

| Item | Path |
|---|---|
| Service checkout | `/home/trav/everflow-generator` |
| Virtualenv | `/home/trav/everflow-generator/.venv` |
| ACE-Step weights | `/home/trav/everflow-generator/models/ace-step` |
| Bearer token file | `/home/trav/everflow-generator/gen-token` (mode 600) |
| Generated WAVs | `/home/trav/everflow-generator/output` |
| Unit | `~/.config/systemd/user/p100-lab-everflow.service` |

The unit reads `GEN_TOKEN_FILE` rather than embedding the token. The same
token file is the host agent's `upstream_token_file`; it must contain a single
32-512 character token with no newlines and mode 600. `/v1/models` returns an
empty list until both workers report ready, which keeps the dashboard
readiness indicator accurate.

## Installation

1. Prepare the service as `trav` (venv, weights, token file, unit in
   `~/.config/systemd/user`, `gpu-engine-idle.sh` peer entry). Start it only
   after confirming both cards are idle.
2. Stage the reviewed unit and installer under
   `/home/trav/inference/everflow-install/`.
3. Apply the host registration as root:

```bash
sudo python3 /home/trav/inference/everflow-install/install-everflow-host.py
```

The installer patches the running dashboard container (engine ID, API
allowlist and frontend label), adds `everflow` to the host agent configuration
and source, ensures the GPU guard includes the unit, rebuilds the dashboard
image from the active one, restarts the agent and dashboard, and verifies the
new engine row. It never starts or stops an inference engine and does not
modify gateway routes or other engines.

Rollback restores the previous agent config, source, guard, Compose overlay and
dashboard image on failure; a private backup is left under
`/opt/p100-lab-everflow-<id>/backup`.
