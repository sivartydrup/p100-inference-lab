# Muse Glimmer 1.5 on Scream MG

**Muse Glimmer 1.5 30B 1M (Scream MG)** is a fixed profile for the upstream
`engine-mg`, written for two Tesla P100 16 GB cards. Its engine ID is
`scream-mg`, its user unit is `p100-lab-scream-mg.service`, it listens on
loopback port 8094, and its gateway model ID is
`scream-mg-muse-glimmer-1.5-30b-1m`.

The profile uses Meta's `Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` (15,686,273,440
bytes, SHA-256
`ded20b3bb3e98b9872a53e6e4c59b4b2e4c77d793c9559ac5c534d415addeb91`), a dense
30B model whose INT4 weights are stored losslessly as Q4_K, together with the
Glimmer picture projector `mmproj-Muse-Glimmer-1.5-30B-INT4.gguf`
(1,664,293,760 bytes, SHA-256
`7b7ccaf0d05732d42c6c41add16616086cffdf426c7c55b9460db82429da2827`). The
configured context is the full **1,048,576 tokens**; clients may request up to
32,768 output tokens. Reasoning, tool calls and pictures are supported; the
installed unit passes `--mmproj`, the host-agent serving profile declares
`vision: true`, and the gateway route advertises text and image input.

The engine is upstream's own CUDA implementation, not a Strata fork. It keeps
the model in VRAM, uses a K/V ring on the sliding-window layers, and runs its
OpenAI-compatible server with an ongoing conversation so a follow-up turn
reads only the new tokens. The gateway and host agent must be present to
publish and control the fixed profile.

## Host layout

| Item | Path |
|---|---|
| Pinned upstream checkout | `~/inference/scream-mg` at `60811b04590bacb99dd10db60dc3b09c86c4d71e` |
| Engine binary | `~/inference/scream-mg/engine-mg/mg` |
| Tokenizer helper | `~/inference/scream-mg/engine-mg/serve/m5n_tok` |
| Picture helper | `~/inference/scream-mg/engine-mg/serve/mg_vis` (CPU; no `mg_vis-gpu` without a third CUDA device) |
| llama.cpp CPU build | `~/inference/scream-mg/llama.cpp` at `7e99755453eb8bde3054c969bc737ae8c5433268` (built in `build-cpu`, symlinked as `build`) |
| Profile directory | `~/inference/scream-mg-1m` |
| Model | `~/inference/scream-mg-1m/models/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` |
| Picture projector | `~/inference/scream-mg-1m/models/mmproj-Muse-Glimmer-1.5-30B-INT4.gguf` |
| Private key and profile | `~/inference/scream-mg-1m/inference-key`, `profile.json` |
| Unit | `~/.config/systemd/user/p100-lab-scream-mg.service` |

`deploy/scream-mg-ready.patch` makes the upstream server report `loaded` or
`unloaded` on `/v1/models`; the host agent and gateway therefore do not treat
the model as available while the engine is still loading.

## Engine update — 1 January 2027

The pin moves from `dcf333f` to `60811b04590bacb99dd10db60dc3b09c86c4d71e`,
combining the 31 December and 1 January upstream work. For this profile:

- writing rose from 84 to **100 tok/s** and code edits from 162 to **196**;
- a snapshot at the end of a long first message lets another conversation
  with the same instructions continue from it: upstream measured first-token
  time dropping **53.4 → 8.2 s** for 16,384-token instructions and 3,000 other
  tokens on two P100, with the same replies;
- compact uniform Q4_K weights save **0.43 GiB/card** (8.30 GiB/card with the
  drafter instead of 8.72), with the same bits;
- faster DFlash 2 prompt injection, tool-name fallback for names such as
  `read.read`/`functions.read`, and a server drain repair so a reply that
  fails midway no longer leaves stale output for the next request;
- `MG_XDMA_WIN=1` and `MG_WGRAPH=1` remain off by default.

The profile format and unit do not change. `deploy/prepare-mg.sh` records the
checkout commit and readiness-patch digest in `.mg-build-id` and rebuilds
`engine-mg/mg` whenever either changes. To update an existing patched
checkout, restage the updated script and patch, reverse the old patch, fetch
the new pin, and rerun preparation:

```bash
git -C ~/inference/scream-mg apply --reverse \
    "$HOME/inference/scream-mg-lab-install/scream-mg-ready.patch"
git -C ~/inference/scream-mg fetch origin 60811b04590bacb99dd10db60dc3b09c86c4d71e
git -C ~/inference/scream-mg checkout --detach 60811b04590bacb99dd10db60dc3b09c86c4d71e
bash ~/inference/scream-mg-lab-install/prepare-mg.sh
```

## Prepare and deploy

Preparation needs Linux, two PCIe Tesla P100 16 GB cards with 16 GiB BAR1
each, CUDA 12.8, g++-13, CMake and about 18 GB of free disk for the model and
projector.
The upstream build refuses to run with less than 30 GiB free RAM and stops
nvcc below 20 GiB.

```bash
git clone https://github.com/Megla123/Scream-P100.git ~/inference/scream-mg
git -C ~/inference/scream-mg checkout --detach 60811b04590bacb99dd10db60dc3b09c86c4d71e
mkdir -p ~/inference/scream-mg-lab-install
cp deploy/prepare-mg.sh deploy/scream-mg-ready.patch \
   deploy/p100-lab-scream-mg.service.example \
   deploy/install-mg-host.py deploy/engine-agent/mg-1m.profile.json \
   ~/inference/scream-mg-lab-install/
bash ~/inference/scream-mg-lab-install/prepare-mg.sh
install -m 644 ~/inference/scream-mg-lab-install/p100-lab-scream-mg.service.example \
   ~/.config/systemd/user/p100-lab-scream-mg.service
```

Preparation applies the readiness patch, builds `engine-mg/mg` (rebuilding when
the pinned commit or patch changes), builds llama.cpp `7e9975545` with `mtmd`
as shared CPU libraries, builds the tokenizer `m5n_tok` and the CPU picture
helper `mg_vis`, downloads and verifies the Muse Glimmer GGUF and projector,
creates a private API key and writes `profile.json` with `--mmproj`. It does
not start the engine or change the cards' power limits. `mg_vis-gpu` is built
only when a separate `llama-cuda60` build exists; this host has no third GPU
for it, so pictures use the CPU `mg_vis` path.

Stage the administrator installer after preparation, then run it as root:

```bash
cp ~/inference/scream-mg-lab-install/p100-lab-scream-mg.service.example \
   ~/inference/scream-mg-lab-install/p100-lab-scream-mg.service
[ -e ~/inference/scream-mg-lab-install/mg-1m.profile.json ] || \
   cp deploy/engine-agent/mg-1m.profile.json ~/inference/scream-mg-lab-install/
sudo python3 /home/trav/inference/scream-mg-lab-install/install-mg-host.py
```

The stage contains `install-mg-host.py`, `p100-lab-scream-mg.service`, and
`mg-1m.profile.json`.

It validates the binaries, model and projector files, profile, key, port and
unit; builds a child dashboard image containing `scream-mg` and the frontend
label; adds the entry to the sealed host agent, the shared GPU idle guard and
the inference gateway; waits for the gateway to be idle before restarting it;
and leaves existing engines and their state untouched. It also raises the host
agent and gateway fixed-profile context ceiling from 1,000,000 to 1,048,576
tokens so the full Muse Glimmer context validates. It is safe to run while
another engine is active and rolls back the configuration if deployment fails.
It does not start or stop the engine.

Use **Engine services** to start the engine and wait for **Ready**, then
select **Muse Glimmer 1.5 30B 1M (Scream MG)** in **Model library** to see the
fixed profile and download an Oh My Pi preset for the gateway. Only one GPU
engine runs at a time.

## Runtime notes

The profile uses the full 1,048,576-token context. The server reserves the
engine's spare positions and bounds each answer to the remaining context.
Upstream main also serves a `/` and `/monitor` page once per second with model
state, speeds, context fill and disk reads; `--no-webui` turns it off. Pictures
are accepted as data URLs and CPU-encoded by `mg_vis`; `--vis-gpu` needs a
separate CUDA sm_60 llama.cpp build with `GGML_CUDA_FORCE_CUBLAS=ON` and a
spare card. Upstream measured about 37 s for a 672×448 picture and 99 s for
1600×900 on 14 CPU threads; those are upstream measurements, not host
acceptance results.
`MG_READ_POWER` is disabled in the unit (`MG_READ_POWER=0`); the upstream
opt-in `MG_READ_POWER=185:1024` raises the cards' limits only while reading a
long prompt and needs password-less `nvidia-smi -pl`.

Long tool calls can be silent on the SSE stream until the complete call is
buffered, which can exceed a client's default idle timeout. The dashboard's
Oh My Pi preset sets both `streamFirstEventTimeoutMs` and
`streamIdleTimeoutMs` to `1800000` ms for this reason.

Upstream reports 100 tok/s writing (59 without drafts), 196 tok/s for edits,
and 433 tok/s reading a 3,635-token prompt at 125 W (486/455 with the opt-in
`MG_READ_POWER=185`). Accuracy against llama.cpp is reported as prompt-logit
KL 0.0009-0.003. Those are upstream measurements; acceptance on this host
requires starting the profile and verifying authenticated discovery,
streaming, reasoning, tool calls and long-prompt recall through the dashboard
and gateway.

The model weights and upstream engine retain their own licenses and are not
bundled in this repository. `llama.cpp` and `mtmd` are needed for pictures and
the tokenizer; Pillow is optional and only affects progressive-JPEG
re-encoding.

Host smoke test (2 January 2027): after updating to `60811b0`, `/health`
returned 200, `/v1/models` reported `loaded`, authenticated chat on port 8094
returned `4`, and streaming completed with `[DONE]`. Gateway routing, image
input, tool calls and long-prompt recall remain untested; the host acceptance
check still needs an authenticated image request through the gateway and
dashboard after starting the profile.
