# Mistral 5 Nano on Scream M5N

**Mistral 5 Nano 95B A7B 256K (Scream M5N)** is a fixed profile for the
upstream `engine-m5n`, written for two Tesla P100 16 GB cards. Its engine ID
is `scream-m5n`, its user unit is `p100-lab-scream-m5n.service`, it listens on
loopback port 8093, and its gateway model ID is
`scream-m5n-nemochonk-nano-95b-a7b-256k`.

The profile uses Unsloth's `UD-Q8_K_XL` GGUF of
`NemoChonk-Nano-95B-A7B-Preview` and Unsloth's `mmproj-F16.gguf` projector.
Despite the name, the shards contain MXFP4 routed experts and BF16 dense
matrices with F32 small tensors; that is the layout `engine-m5n` loads. The
main file has no MTP block, so the engine runs with MTP off; the 262,144-token
context doubles the upstream-tested 128K recipe while keeping a useful expert
cache (see [Context limit](#context-limit-and-memory-tradeoff)). Images are
encoded on the CPU by `m5n_vis`.

## Host layout

| Item | Path |
|---|---|
| Pinned upstream checkout | `~/inference/scream-m5n` at `db6cbea6a3170e1ffe17f9571a7781ed0fc19594` |
| Engine binary | `~/inference/scream-m5n/engine-m5n/m5n` |
| Tokenizer and picture encoder | `~/inference/scream-m5n/engine-m5n/serve/m5n_tok`, `m5n_vis` |
| llama.cpp helper build | `~/inference/scream-m5n/llama.cpp` at `b8cf501a3b19f7c474770e1af8dc87d58af4f9de` |
| Profile directory | `~/inference/scream-m5n-256k` |
| Models | `~/inference/scream-m5n-256k/models` (two UD-Q8_K_XL shards and `mmproj-F16.gguf`) |
| Private key and profile | `~/inference/scream-m5n-256k/inference-key`, `profile.json` |
| Unit | `~/.config/systemd/user/p100-lab-scream-m5n.service` |

`deploy/scream-m5n-unsloth.patch` changes the loader to treat a missing
`nemochonk.nextn_predict_layers` metadata key as zero (the unsloth file has no
MTP block) and makes `/v1/models` report `unloaded` until the engine is ready.

## Prepare and deploy

```bash
git clone https://github.com/Megla123/Scream-P100.git ~/inference/scream-m5n
git -C ~/inference/scream-m5n checkout --detach db6cbea6a3170e1ffe17f9571a7781ed0fc19594
mkdir -p ~/inference/scream-m5n-lab-install
cp deploy/prepare-m5n.sh deploy/scream-m5n-unsloth.patch \
   deploy/p100-lab-scream-m5n.service.example \
   deploy/install-m5n-host.py deploy/engine-agent/m5n-256k.profile.json \
   ~/inference/scream-m5n-lab-install/
bash ~/inference/scream-m5n-lab-install/prepare-m5n.sh
cp ~/inference/scream-m5n-lab-install/p100-lab-scream-m5n.service.example \
   ~/.config/systemd/user/p100-lab-scream-m5n.service
```

Preparation builds `engine-m5n`, pins and builds llama.cpp for the CPU
tokenizer/vision helpers, downloads and verifies the unsloth shards and
projector, creates a private key and writes `profile.json`. It needs CUDA 12.8,
g++-13, CMake, `ffmpeg`/`ffprobe` in `PATH` (for WebP pictures; PNG/JPEG
decode without it), about 60 GB of free disk for the model files and 64 GB of
RAM while the engine is loaded.

Stage the administrator installer after preparation, then run it as root:

```bash
cp ~/inference/scream-m5n-lab-install/p100-lab-scream-m5n.service.example \
   ~/inference/scream-m5n-lab-install/p100-lab-scream-m5n.service
[ -e ~/inference/scream-m5n-lab-install/m5n-256k.profile.json ] || \
   cp deploy/engine-agent/m5n-256k.profile.json ~/inference/scream-m5n-lab-install/
sudo python3 /home/trav/inference/scream-m5n-lab-install/install-m5n-host.py
```

The stage contains `install-m5n-host.py`, `p100-lab-scream-m5n.service`, and
`m5n-256k.profile.json`.

It validates the binaries, model files, profile and unit; adds `scream-m5n` to
the dashboard image and runtime engine list, the sealed host agent, the shared
GPU guard and the gateway; restarts the agent and gateway only when idle; and
leaves the engine state untouched. It is safe to run while the engine is
already running.

Use **Engine services** to start the engine (wait for **Ready**), then select
**Mistral 5 Nano 95B A7B 256K (Scream M5N)** in **Model library** and use the
gateway model ID above. Only one GPU engine runs at a time.

## Context limit and memory tradeoff

`engine-m5n` stores FP16 K/V for eight MQA layers on each card: 10 KiB per
token position per card. That memory comes out of the VRAM available for the
MXFP4 expert cache, so context length directly reduces the number of expert
slots. Measured with the same model and CLI benchmark:

| Context | Expert slots/card | Slots | Code write tok/s | Long-prompt write tok/s |
|---:|---:|---:|---:|---:|
| 131,072 (128K) | 5,329-5,853 | 37-41 % | 64.3 | 50.2 |
| 262,144 (256K) | 4,512-5,047 | 31-35 % | 61.5 | 47.0 |
| 524,288 (512K) | 2,880-3,435 | 20-24 % | 51.2 | 39.1 |
| 786,432 (768K) | 1,246-1,822 | 9-13 % | 39.3 | 30.0 |
| 1,048,576 (1M) | 0-210 | 0-1.5 % | 18.4 | crashed with 0 slots |

**256K is the practical sweet spot:** it doubles the context while losing
about 4-6 % of writing speed and keeping ~31-35 % of experts cached. 512K
costs about 20-22 % of writing speed; 768K costs ~40 %. 1M leaves essentially
no expert cache and crashed on the 4,198-token prompt run with zero slots, so
the full 1M model context is not usable on two 16 GB P100s with this engine.

## Measured on the current lab server

Measured 20 December 2026 on `p100-inference-server` (2 x Tesla P100 16 GB,
200 W power limit, host governor `schedutil`, `min_perf_pct` 34, MTP off,
`M5N_READ_POWER=0`). The upstream numbers are from the engine README at 125 W
with the host CPU at full clock. The upstream-method CLI numbers below were
measured on the earlier 128K profile; the 256K profile measurements are in the
context table above. The 256K profile was then verified end-to-end again:
direct and gateway checks passed, with 3,914-token prompt recall at 679.6 /
709.6 tok/s and writing after it at 50.4 / 51.5 tok/s (direct / gateway).
A 142,742-token prompt read at 528.2 tok/s and wrote at 36.4 tok/s after it;
a follow-up recall request reused 139,264 cached tokens, read 3,484 new tokens
at 380.3 tok/s, wrote at 40.7 tok/s, and answered `cobalt kettle seven`.

| Test | This server | Upstream README |
|---|---:|---:|
| Code writing, one token at a time (`c_code`, 1,024 tokens) | 68.03 tok/s | 66-70 tok/s full clock; 55-59 powersave |
| 4,198-token prompt, chunks of 2,048 | 555.4 tok/s | 665 tok/s |
| Writing after the 4,198-token prompt | 53.17 tok/s | ~53 tok/s |
| 33,577-token prompt, chunks of 2,048 | 562.4 tok/s | ~600 tok/s |
| Writing after the 33,577-token prompt | 48.78 tok/s | 39-43 tok/s |
| Gateway short streaming generation | 71.8 tok/s | — |
| Gateway 3,914-token recall prompt | 691.2 tok/s | — |

Correctness against the pinned llama.cpp `b8cf501a3` CPU reference on
`tools/prompts/c_code.txt`: prompt logits KL mean 0.00010, median 0.00000,
max 0.00147; top-1 same 152/152; top-5 overlap mean 4.92. The direct and
gateway checks passed chat, streaming, tool call
(`weather({"town":"Graz"})`), vision (`Red`), and long-prompt recall
(`cobalt kettle seven`). Results are in
`outputs/scream-p100/m5n/`.
