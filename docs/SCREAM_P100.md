# Scream P100 Flash-Next

For two coding agents, see the separate [queued 256K profile](SCREAM_TWO_AGENT.md).
It preserves the existing 512K option and uses the measured 12GiB conversation cache.

For offline preparation of slot/context experiments, see the
[concurrency test plan](SCREAM_CONCURRENCY.md). Its execution mode is reserved
for an operator-confirmed maintenance window; preparation does not interrupt
the serving engine.

Use **Scream P100** in Engine services. Stop the running engine and wait
for both cards to become idle, then start Scream and wait for **Ready**.
Select **Flash Next IQ3_S 256K (Scream P100)** in Model library to see the
profile limits and download an Oh My Pi preset for the shared gateway.
The model ID is `scream-flash-next-iq3-s`.

The service uses the upstream IQ3_S 64 GB recipe at 262,144 tokens. It
uses exact expert routing, one slot, MTP and prompt lookup. The lookup
table is memory-mapped from NVMe and read through the Linux page cache.
The optional image projector runs on the CPU. Keep room in the context
window for generated tokens.

## Host installation

The profile needs Linux, two PCIe Tesla P100s with 16 GiB VRAM and 16 GiB
BAR1 each, CUDA 12, a compatible G++ and NVMe storage. The engine revision
is `dcf333f43ab7d66db6cfccdbd7c0276b69771a1d`. Its setup script pins the
Strata API server at v0.2.9 and checks the ISTA-DASLab shards and vision
projector with SHA-256.

```bash
cd ~/inference
git clone https://github.com/Megla123/Scream-P100.git scream-p100
cd scream-p100
git checkout --detach dcf333f43ab7d66db6cfccdbd7c0276b69771a1d
CUDA=/usr/local/cuda-12.8 bash build.sh
umask 077
CUDA=/usr/local/cuda-12.8 bash setup.sh "$HOME/inference/scream-flash-next" \
    --models "$HOME/inference/models/scream-flash-next-iq3_s" --ram 64 --gpu 0,1
```

In the generated private `profile.json`, set `model_name` to
`scream-flash-next-iq3-s`, `port` to `8085` and `api_key` to a distinct
random key. Store the same key in a private `inference-key` file next to
the profile for the gateway and agent. Install the [user unit](../deploy/p100-lab-scream.service.example)
and [shared GPU guard](../deploy/gpu-engine-idle.sh), then reload the user
manager. Review the [upstream guide](https://github.com/Megla123/Scream-P100/blob/dcf333f43ab7d66db6cfccdbd7c0276b69771a1d/docs/GUIDE.md#64-gb-of-ram)
for the settings and expected startup memory.

Add a `scream` engine to the sealed [host agent](ENGINE_AGENT.md)
configuration with the unit's absolute path, file digest, loopback
endpoint, key path and label. For fixed services, an optional
`serving_profile` object publishes the configured model in the dashboard.
Use the same alias, context and capabilities in the
[gateway route](INFERENCE_GATEWAY.md).

```json
{
  "alias": "scream-flash-next-iq3-s",
  "quantization": "IQ3_S",
  "context": 262144,
  "max_output": 4096,
  "reasoning": true,
  "vision": true
}
```

The guide's benchmarks use a freshly loaded engine. Record cache state,
GPU power limit, the prompt size and the time to the first **content or
reasoning token** when comparing inference. Strata can send an initial
stream event containing only the assistant role.

## Flash-Next 512K

**Scream P100 512K** uses the same IQ3_S weights, tokenizer, drafter,
and vision projector. Its separate profile extends the trained 262,144
positions to 524,288 with YaRN x2. Leave space for the response inside
the total context window. Stop the running engine and wait until both
cards are idle before starting this profile. In Oh My Pi, select
`p100/scream-flash-next-iq3-s-512k`.

Generate the second profile with the pinned upstream
`profile/fill_profile.py --model iq3_s --ram 96 --route-prior 0 --gpu 0,1`
and pass the existing model, MTP, tokenizer, and vision paths. Create the
separate logs directory before startup and save the profile to
`~/inference/scream-flash-next-512k/profile.json`. Give it the 512K model
ID, loopback port 8087, and its own private API key. From this lab checkout,
apply the idle parking patch before (re)building the engine, then configure
the generated 512K profile:

```bash
git -C ~/inference/scream-p100 apply "$PWD/deploy/scream-idle-park.patch"
(cd ~/inference/scream-p100 && CUDA=/usr/local/cuda-12.8 bash build.sh)
python3 deploy/set-scream-cache.py ~/inference/scream-flash-next-512k/profile.json
```

The profile keeps its idle KV cache on the GPUs for 10 minutes before parking
it in RAM when the KV cache is borrowing expert slots. The parked conversation
cache has a budget of 6.5 GiB. These settings are passed by the 512K profile.
Other profiles retain the engine's 120-second default unless they set their own
idle parking delay.

Install the
[512K unit](../deploy/p100-lab-scream-512k.service.example), then admit the
`scream-512k` endpoint with context 524288 in the agent and gateway.
The [upstream profile guide](https://github.com/Megla123/Scream-P100/blob/main/docs/GUIDE.md#install)
describes the KV cache and RAM requirements.

## Inkling 2 Mini

The Scream repository's [Inkling runner](https://github.com/Megla123/Scream-P100/blob/dcf333f43ab7d66db6cfccdbd7c0276b69771a1d/docs/INKLING2.md)
uses its own engine. The lab tested the pinned build at 262,144 tokens
with FP16 KV, DSpark and the CPU vision projector. Select **Inkling 2 Mini**
in Engine services to load it, then use `p100/inkling2-mini` in Oh My Pi.
Its fixed profile is also visible in Model library.

Install the [Inkling unit](../deploy/p100-lab-inkling.service.example) and
[authenticated launcher](../deploy/inkling-server.py) after building and
preparing the pinned upstream artifacts. The launcher takes a private key
from `~/.config/p100-gateway/inkling-key` and listens on `127.0.0.1:8086`.
Add the `inkling` unit and profile to the host agent and gateway with
the same procedure as Scream. The launcher accepts inline image data URLs.

## Scream Q4E (Qwen4 35B A3B)

The separate [Qwen4 35B A3B 768K on Scream Q4E](QWEN4_Q4E.md) profile uses the
upstream `q4e` engine on its own checkout and service unit. Its engine ID is
`scream-q4e`, its gateway model ID is `scream-q4e-qwen4-35b-a3b-768k`, and it
serves UD-Q4_K_XL at 786,432 tokens with embedded MTP and image input encoded
on the cards (`q4e_vis`, with the CPU encoder as fallback). Upstream main now
uses q4e's 1 January 2027 read and writing settings (244 tok/s fresh, 324 new
code, 420/426 edits and 2,173 tok/s reading 38.8k at 125 W), and preparation
regenerates both profiles with those settings.

## DeepSeek V4.1 Flash on Scream DS4.1

The separate [DeepSeek V4.1 Flash 1214 512K on Scream DS4.1](DS4.md) profile
uses the upstream `engine-ds4` on its own checkout and service unit. Its engine
ID is `scream-ds41`, its gateway model ID is
`scream-ds41-deepseek-v4.1-flash-512k`, and it serves the ISTA-DASLab GSQ-RCO
IQ1_M shards plus the Engram table at 524,288 tokens with reasoning and text
only. The pin to upstream `60811b0` adds the failed-reply server repair while
keeping the P100 kernels; see [DS4.md](DS4.md) for the host layout, limits and
the CPU-expert build behavior.

## Muse Glimmer 1.5 on Scream MG

The separate [Muse Glimmer 1.5 on Scream MG](MG.md) profile uses the upstream
`engine-mg` on its own checkout and service unit. Its engine ID is `scream-mg`,
its gateway model ID is `scream-mg-muse-glimmer-1.5-30b-1m`, and it keeps the
full 1,048,576-token context on the cards. Upstream main adds `--mmproj`
pictures (CPU or a third CUDA device) and a `/monitor` page. The installed
host profile passes the Glimmer projector
`mmproj-Muse-Glimmer-1.5-30B-INT4.gguf` and declares `vision: true`; pictures
are encoded on the CPU because the host has no third GPU. Upstream `60811b0`
also adds same-instruction snapshot reuse, compact Q4_K weights (0.43 GiB/card
less), faster DFlash 2 prompt injection and the failed-reply server repair;
writing is 100 tok/s and edits 196 tok/s upstream.

## Mistral 5 Nano on Scream M5N

The separate [Mistral 5 Nano on Scream M5N](M5N.md) profile uses the upstream
`engine-m5n` on its own checkout and service unit. Its engine ID is
`scream-m5n`, its gateway model ID is
`scream-m5n-nemochonk-nano-95b-a7b-1m`, and it serves the Unsloth UD-Q8_K_XL
build at 1,048,576 tokens. On upstream main the cards encode pictures by
default (`--vis-on cpu` keeps the CPU path), conversations can park in RAM,
and `-c` accepts up to 1,048,576 positions; the installed host profile uses
that full 1M limit.

Host acceptance reports are private operator artifacts, excluded from this repository.
The historical checks exercised streaming, tool calls and image input at 150 W per card.
Recall prompts covered 41,840 tokens for Flash-Next and 36,142 for Inkling;
these checks do not establish full-window recall or multi-slot capacity.

The current 512K gateway route advertises 8,192 output tokens; the 256K route
advertises 4,096. Set `max_output` in the private gateway routes configuration.
Agent `serving_profile.max_output` is separate metadata used in dashboard exports;
keep it aligned when changing an admitted host configuration. No settings are
changed automatically by checking out this repository.
