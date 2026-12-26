# Muse Glimmer 1.5 on Scream MG

**Muse Glimmer 1.5 30B 1M (Scream MG)** is a fixed profile for the upstream
`engine-mg`, written for two Tesla P100 16 GB cards. Its engine ID is
`scream-mg`, its user unit is `p100-lab-scream-mg.service`, it listens on
loopback port 8094, and its gateway model ID is
`scream-mg-muse-glimmer-1.5-30b-1m`.

The profile uses Meta's `Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` (15,686,273,440
bytes, SHA-256
`ded20b3bb3e98b9872a53e6e4c59b4b2e4c77d793c9559ac5c534d415addeb91`), a dense
30B model whose INT4 weights are stored losslessly as Q4_K. The configured
context is the full **1,048,576 tokens**; clients may request up to 32,768
output tokens. Reasoning and tool calls are supported. Pictures are not yet
wired to `engine-mg`, so the profile declares text-only input.

The engine is upstream's own CUDA implementation, not a Strata fork. It keeps
the model in VRAM, uses a K/V ring on the sliding-window layers, and runs its
OpenAI-compatible server with an ongoing conversation so a follow-up turn
reads only the new tokens. The gateway and host agent must be present to
publish and control the fixed profile.

## Host layout

| Item | Path |
|---|---|
| Pinned upstream checkout | `~/inference/scream-mg` at `10648bce17d1555195077e0368591fe91b2ec7cc` |
| Engine binary | `~/inference/scream-mg/engine-mg/mg` |
| Tokenizer helper | `~/inference/scream-mg/engine-mg/serve/m5n_tok` |
| llama.cpp CPU build | `~/inference/scream-mg/llama.cpp` at `b8cf501a3b19f7c474770e1af8dc87d58af4f9de` |
| Profile directory | `~/inference/scream-mg-1m` |
| Model | `~/inference/scream-mg-1m/models/Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf` |
| Private key and profile | `~/inference/scream-mg-1m/inference-key`, `profile.json` |
| Unit | `~/.config/systemd/user/p100-lab-scream-mg.service` |

`deploy/scream-mg-ready.patch` makes the upstream server report `loaded` or
`unloaded` on `/v1/models`; the host agent and gateway therefore do not treat
the model as available while the engine is still loading.

## Prepare and deploy

Preparation needs Linux, two PCIe Tesla P100 16 GB cards with 16 GiB BAR1
each, CUDA 12.8, g++-13, CMake and about 16 GB of free disk for the model.
The upstream build refuses to run with less than 30 GiB free RAM and stops
nvcc below 20 GiB.

```bash
git clone https://github.com/Megla123/Scream-P100.git ~/inference/scream-mg
git -C ~/inference/scream-mg checkout --detach 10648bce17d1555195077e0368591fe91b2ec7cc
mkdir -p ~/inference/scream-mg-lab-install
cp deploy/prepare-mg.sh deploy/scream-mg-ready.patch \
   deploy/p100-lab-scream-mg.service.example \
   deploy/install-mg-host.py deploy/engine-agent/mg-1m.profile.json \
   ~/inference/scream-mg-lab-install/
bash ~/inference/scream-mg-lab-install/prepare-mg.sh
install -m 644 ~/inference/scream-mg-lab-install/p100-lab-scream-mg.service.example \
   ~/.config/systemd/user/p100-lab-scream-mg.service
```

Preparation applies the readiness patch, builds `engine-mg/mg`, builds the
pinned llama.cpp CPU tokenizer and `m5n_tok`, downloads and verifies the
Muse Glimmer GGUF, creates a private API key and writes `profile.json`. It
does not start the engine or change the cards' power limits.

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

It validates the binaries, model file, profile, key, port and unit; builds a
child dashboard image containing `scream-mg` and the frontend label; adds the
entry to the sealed host agent, the shared GPU idle guard and the inference
gateway; waits for the gateway to be idle before restarting it; and leaves
existing engines and their state untouched. It also raises the host agent and
gateway fixed-profile context ceiling from 1,000,000 to 1,048,576 tokens so
the full Muse Glimmer context validates. It is safe to run while another
engine is active and rolls back the configuration if deployment fails. It
does not start or stop the engine.

Use **Engine services** to start the engine and wait for **Ready**, then
select **Muse Glimmer 1.5 30B 1M (Scream MG)** in **Model library** to see the
fixed profile and download an Oh My Pi preset for the gateway. Only one GPU
engine runs at a time.

## Runtime notes

The profile uses the full 1,048,576-token context. The server reserves the
engine's spare positions and bounds each answer to the remaining context.
`MG_READ_POWER` is disabled in the unit (`MG_READ_POWER=0`); the upstream
opt-in `MG_READ_POWER=185:1024` raises the cards' limits only while reading a
long prompt and needs password-less `nvidia-smi -pl`.

Long tool calls can be silent on the SSE stream until the complete call is
buffered, which can exceed a client's default idle timeout. The dashboard's
Oh My Pi preset sets both `streamFirstEventTimeoutMs` and
`streamIdleTimeoutMs` to `1800000` ms for this reason.

Upstream reports 48 tok/s writing and 345 tok/s reading a 3,635-token prompt
at the cards' 125 W limit, and 399 tok/s reading with the opt-in 185 W limit.
Accuracy against llama.cpp is reported as prompt-logit KL 0.0009-0.003. Those
are upstream measurements; acceptance on this host requires starting the
profile and verifying authenticated discovery, streaming, reasoning, tool
calls and long-prompt recall through the dashboard and gateway.

The model weights and upstream engine retain their own licenses and are not
bundled in this repository.
