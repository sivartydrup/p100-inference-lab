# DeepSeek V4.1 Flash on Scream DS4.1

**DeepSeek V4.1 Flash 1214 512K (Scream DS4.1)** is a fixed profile for the
upstream `engine-ds4` on two Tesla P100 16 GB cards. Its engine ID is
`scream-ds41`, its user unit is `p100-lab-scream-ds41.service`, it listens on
loopback port 8095, and its gateway model ID is
`scream-ds41-deepseek-v4.1-flash-512k`.

The profile uses ISTA-DASLab's `DeepSeek-V4.1-Flash-1214-GSQ-RCO-GGUF` IQ1_M
shards (552B parameters, 40 layers of 384 experts), the separate Engram table
(`DeepSeek-V4.1-Flash-1214-Engram-IQ4_NL.gguf`), and the model's DSpark drafter
converted to `dspark.gguf`. Reasoning and tool calls are supported; the engine
has no vision path, so the profile declares `vision: false`.

The upstream engine is a test build. Its README records real-model V4.1 Flash
measurements at 64K; the current host profile is configured for **524,288
tokens** by the deployment update script, so treat long-context recall as
requiring its own acceptance check. The host gateway advertises 65,536 output
tokens for this alias.

## Host layout

| Item | Path |
|---|---|
| Pinned upstream checkout | `~/inference/scream-ds4` at `60811b04590bacb99dd10db60dc3b09c86c4d71e` |
| Engine binary | `~/inference/scream-ds4/engine-ds4/ds41` (`MODEL=v41`) |
| Tokenizer helper | `~/inference/scream-ds4/engine-ds4/serve/ds4_tok` |
| llama.cpp helper build | `~/inference/llama-ds41` at `1d113fe07aaf9ab8cd2348b386df10c6df711374` |
| Profile directory | `~/inference/scream-ds41-64k` (legacy name; profile runs 512K) |
| Models | `~/inference/scream-ds41-64k/models`: five IQ1_M shards, `DeepSeek-V4.1-Flash-1214-Engram-IQ4_NL.gguf`, `dspark.gguf` (source `dspark-DeepSeek-V4.1-Flash-1214-MXFP4.gguf` also present) |
| Private key and profile | `~/inference/scream-ds41-64k/inference-key`, `profile.json` |
| Unit | `~/.config/systemd/user/p100-lab-scream-ds41.service` |
| Engine-agent profile | [`deploy/engine-agent/ds41-512k.profile.json`](../deploy/engine-agent/ds41-512k.profile.json) |

The installed unit's `Description` still says `64K` and the profile directory
is named `scream-ds41-64k`; both are historical names. The actual command uses
`--alias scream-ds41-deepseek-v4.1-flash-512k` and `-c 524288`.

## Engine update — 1 January 2027

The pin moves from `dcf333f` to `60811b04590bacb99dd10db60dc3b09c86c4d71e`.
Upstream's P100 kernels are unchanged. The cumulative update adds the
30-31 December defaults (`DS4_XWORDS=1` host-memory exchange for machines
without P2P, `DS4_EG_AHEAD=1` Engram read overlap, and 4 GiB conversation
parking in RAM), the shared server repair so a reply that failed midway no
longer leaves stale output for the next request, and the shared CUDA/glibc
toolchain probe. Optional features that stay off in this profile:

- `AVX2=1` enables CPU experts on non-VNNI processors, but upstream has not
  tested it beside P100s and it makes greedy replies non-deterministic while
  the CPU computes experts. The unit keeps `DS4_CPU_THREADS=0` and
  `DS4_PF_SHARE=0`.
- `NVCC_APPEND_FLAGS=-DDS4_V41X=1` enables V4.1 host KV, int8 index keys and
  candidate lists for cards before Pascal; it is opt-in and not run here.

`deploy/scream-ds4-low-effort.patch` still applies to `60811b0`, and the
profile and unit do not change. To update an existing patched checkout:

```bash
git -C ~/inference/scream-ds4 apply --reverse "$PWD/deploy/scream-ds4-low-effort.patch"
git -C ~/inference/scream-ds4 fetch origin 60811b04590bacb99dd10db60dc3b09c86c4d71e
git -C ~/inference/scream-ds4 checkout --detach 60811b04590bacb99dd10db60dc3b09c86c4d71e
git -C ~/inference/scream-ds4 apply "$PWD/deploy/scream-ds4-low-effort.patch"
(cd ~/inference/scream-ds4 && \
    MODEL=v41 ARCH=sm_60 PATH=/usr/local/cuda-12.8/bin:$PATH bash engine-ds4/build.sh)
```

Restart **Scream DS4 512K** from Engine services after the rebuild.

## Build and prepare

The engine needs Linux, two PCIe Tesla P100 16 GB cards, CUDA 12.8, g++-13,
and enough host memory for the expert tables (the deployment autoload guard
requires at least 116 GiB free RAM). The model files and Engram table occupy
about 230 GiB of disk. Do not load another GPU engine at the same time.

```bash
git clone https://github.com/Megla123/Scream-P100.git ~/inference/scream-ds4
git -C ~/inference/scream-ds4 checkout --detach 60811b04590bacb99dd10db60dc3b09c86c4d71e
git -C ~/inference/scream-ds4 apply \
    "$PWD/deploy/scream-ds4-low-effort.patch"
(cd ~/inference/scream-ds4 && \
    MODEL=v41 ARCH=sm_60 PATH=/usr/local/cuda-12.8/bin:$PATH bash engine-ds4/build.sh)
```

`engine-ds4/build.sh` checks the processor for AVX-512 VNNI. The host CPU has
none, so the default build prints a warning and leaves the CPU expert code out;
the cards compute every expert. This matches the unit's `DS4_CPU_THREADS=0`.
`VNNI=1` or `VNNI=0` forces a build for another machine; `AVX2=1` is the new
opt-in CPU-expert build described above.

The tokenizer is built against llama.cpp `1d113fe07aaf9ab8cd2348b386df10c6df711374`
as a shared library in `~/inference/llama-ds41/build/bin`; the engine's
`serve/ds4_tok.cpp` links `-lllama -lggml -lggml-base` with that rpath.

The model files are downloaded separately (see the upstream
[engine-ds4 README](https://github.com/Megla123/Scream-P100/blob/60811b04590bacb99dd10db60dc3b09c86c4d71e/engine-ds4/README.md)).
`dspark.gguf` is produced from `dspark-DeepSeek-V4.1-Flash-1214-MXFP4.gguf`
with `tools/dspark_to_gguf` and `tools/dspark_keep.txt`.

The host unit example is
[`deploy/p100-lab-scream-ds41.service.example`](../deploy/p100-lab-scream-ds41.service.example).
It sets `DS4_ENGRAM` to the Engram file, `DS4_MTP` to `dspark.gguf`,
`DS4_CPU_THREADS=0`, `DS4_PF_SHARE=0`, `LimitMEMLOCK=infinity` and
`TimeoutStopSec=120`, and starts the server on port 8095 with `-c 524288`.
Add the `scream-ds41` unit, engine-agent profile and gateway model route using
the same reviewed procedure as the other fixed Scream profiles; the host's
`~/inference/scream-ds41-lab-install/` holds the deployed administrator
scripts and backups.

## Start and use

Stop any other GPU engine from **Engine services** and wait for both cards to
be idle. Start **Scream DS4 512K**, wait for **Ready**, and use
`scream-ds41-deepseek-v4.1-flash-512k` through the gateway on port 8090.
Loading takes several minutes and pins the expert tables; the unit has
`MemorySwapMax=0`.

`deploy/scream-ds4-low-effort.patch` is the host's local server change that
maps `reasoning_effort=low` to a 20-token thinking budget. The host builds
without AVX-512 VNNI and the unit keeps the CPU-expert paths disabled.

Upstream reports 1,278 tok/s reading 16,384 new tokens and 42 tok/s writing
with DSpark on its test machine (two P100 at 175 W, i9-10900X, 147 GB RAM).
Those are upstream measurements. Host smoke test (2 January 2027): after
rebuilding `60811b0`, `/health` returned 200, `/v1/models` listed
`scream-ds41-deepseek-v4.1-flash-512k`, and authenticated non-streaming and
streaming requests on port 8095 returned `4` and `[DONE]`. Tool calls,
reasoning and long-prompt recall through the authenticated gateway on this
host still require acceptance before treating the profile as accepted.
