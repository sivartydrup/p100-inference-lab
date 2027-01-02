# Mistral 5 Nano on Scream M5N

**Mistral 5 Nano 95B A7B 1M (Scream M5N)** is a fixed profile for the
upstream `engine-m5n`, written for two Tesla P100 16 GB cards. Its engine ID
is `scream-m5n`, its user unit is `p100-lab-scream-m5n.service`, it listens on
loopback port 8093, and its gateway model ID is
`scream-m5n-nemochonk-nano-95b-a7b-1m`. The data directory and staged profile
filename retain their legacy `256k` names; the configured context is
1,048,576 tokens.

The profile uses Unsloth's `UD-Q8_K_XL` GGUF of
`NemoChonk-Nano-95B-A7B-Preview` and Unsloth's `mmproj-F16.gguf` projector.
Despite the name, the shards contain MXFP4 routed experts and BF16 dense
matrices with F32 small tensors; that is the layout `engine-m5n` loads. The
main file has no MTP block (no `mtp`/`nextn` tensors in its GGUF); the lab
fetches ggml-org's `mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf` beside the
model and the engine reads it as this model's MTP draft head (`M5N_MTP=1` in
`run_server.sh`; see [MTP head and VRAM reserve](#mtp-head-vram-reserve-and-suffix-prompts-1-january-2027)).
It also pins `M5N_SHORT=0`; see the upgrade measurements below for why. The
host profile uses the full 1,048,576-token
context; see
[Context limit](#context-limit-and-memory-tradeoff) for the memory tradeoff.
On upstream main the cards encode pictures by default; `--vis-on cpu` keeps
the CPU `m5n_vis` path.

## Host layout

| Item | Path |
|---|---|
| Pinned upstream checkout | `~/inference/scream-m5n` at `60811b04590bacb99dd10db60dc3b09c86c4d71e` |
| Engine binary | `~/inference/scream-m5n/engine-m5n/m5n` |
| Tokenizer and picture encoder | `~/inference/scream-m5n/engine-m5n/serve/m5n_tok`, `m5n_vis` |
| llama.cpp helper build | `~/inference/scream-m5n/llama.cpp` at `b8cf501a3b19f7c474770e1af8dc87d58af4f9de` |
| Profile directory | `~/inference/scream-m5n-256k` |
| Models | `~/inference/scream-m5n-256k/models` (two UD-Q8_K_XL shards, `mmproj-F16.gguf`, ggml-org `mtp-…-MXFP4.gguf` and its `mtp-<model file name>.gguf` symlink) |
| Private key and profile | `~/inference/scream-m5n-256k/inference-key`, `profile.json` |
| Unit | `~/.config/systemd/user/p100-lab-scream-m5n.service` |

The shared `gpu-engine-idle.sh` guard requires at least two GPUs and that
every present GPU is idle (at least 14 GiB free) and below 75 °C; it accepts
this host's three P100s.

`deploy/scream-m5n-unsloth.patch` makes `/v1/models` report `unloaded` until
the engine is ready. Upstream main already treats a missing
`nemochonk.nextn_predict_layers` metadata key as zero, so the patch no longer
changes the loader.

`deploy/scream-m5n-local.patch` keeps this lab's engine work on top of the
pinned upstream tree: the server's prefix prompt/CSV token cache (including
the bounded per-special-token piece cache for forked or edited prompts), the
opt-in BF16-to-Q8_0 dense load (`M5N_Q8_W=1`), the `k_mvTs` all-rows-in-bounds
kernel path, and `__ldcs` streaming weight loads. It also sets
`M5N_VRAM_FREE=512` (the MTP head's weights cost ~105 expert slots; this
reserve buys 243 back) and `M5N_SHORT=0` because upstream's 27 December
short-turn reader leaves the following long request's decode measurably slower
on this upload. It adds the GENP suffix protocol to `q4e_serve.cpp`
(in-place token-id parsing; the server sends only the appended token suffix
when a prompt extends one already sent to the engine, with a full-prompt retry
if the engine no longer holds the base), and parallelises the host
token-embedding dequantisation of prompt groups. The unit enables
`M5N_Q8_W=1`; because the Unsloth upload has BF16 dense matrices, this is
where much of the writing speed comes from. The unit example leaves MTP and
the VRAM reserve to `run_server.sh`.

The pinned upstream tree includes the 29 December–1 January M5N work:
404 Engine-style writing kernels, joined launches, batched window attention,
private expert pages, the `M5N_COLD` expert-retention policy,
processor-computed missing experts (`M5N_CPU`) with native AVX2 support, the
monitor and optional Strata web UI, and the server drain fix. This host's
Xeon E5-2698 v4 has no AVX-512, so the tree is built with `AVX2=1`.
Upstream's `M5N_CPU=auto` uses 5 threads a card on an AVX2 build; the local
patch defaults `M5N_CPU=9` because 9 threads measured faster on edit decode
(272.2 vs 265.5 tok/s) with equal outputs. The former
`deploy/scream-m5n-avx2.patch` is retired: upstream now implements the AVX2
path itself.

## Prepare and deploy

```bash
git clone https://github.com/Megla123/Scream-P100.git ~/inference/scream-m5n
git -C ~/inference/scream-m5n checkout --detach 60811b04590bacb99dd10db60dc3b09c86c4d71e
mkdir -p ~/inference/scream-m5n-lab-install
cp deploy/prepare-m5n.sh deploy/scream-m5n-unsloth.patch \
   deploy/scream-m5n-local.patch \
   deploy/p100-lab-scream-m5n.service.example \
   deploy/install-m5n-host.py deploy/engine-agent/m5n-256k.profile.json \
   ~/inference/scream-m5n-lab-install/
bash ~/inference/scream-m5n-lab-install/prepare-m5n.sh
cp ~/inference/scream-m5n-lab-install/p100-lab-scream-m5n.service.example \
   ~/.config/systemd/user/p100-lab-scream-m5n.service
```

Preparation applies both patches, builds `engine-m5n` with `AVX2=1`, pins and builds
llama.cpp for the CPU tokenizer/vision helpers (the 27 December `m5n_tok`
uses `std::thread`, so its compile line adds `-pthread`), downloads and
verifies the unsloth shards and projector plus ggml-org's MTP head
(`mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf`, linked beside the model as
`mtp-<model file name>.gguf`), creates a private key and writes
`profile.json`. It needs CUDA 12.8, g++-13, CMake, `ffmpeg`/`ffprobe` in
`PATH` (for WebP pictures; PNG/JPEG decode without it), about 60 GB of free
disk for the model files and 64 GB of RAM while the engine is loaded.
`prepare-m5n.sh` records the checkout commit and patch digest in
`~/.m5n-build-id` inside the checkout and rebuilds `m5n` when they change.

To move an existing 1M installation to a newer pinned upstream revision, back
up the checkout's local changes and unit, stage the updated `prepare-m5n.sh`,
both patches and the unit example as above, then:

```bash
git -C ~/inference/scream-m5n fetch origin 60811b04590bacb99dd10db60dc3b09c86c4d71e
git -C ~/inference/scream-m5n checkout --detach 60811b04590bacb99dd10db60dc3b09c86c4d71e
bash ~/inference/scream-m5n-lab-install/prepare-m5n.sh
```

`prepare-m5n.sh` re-applies both patches, sees the changed build id in
`~/.m5n-build-id`, rebuilds `m5n`, and recompiles `m5n_tok` with `-pthread`
(for the 27 December tokenizer cache). If the unit file changes, install the
new unit and run `deploy/update-m5n-metadata.py` as root so the sealed agent
re-pins the new unit digest before restarting the engine.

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
**Mistral 5 Nano 95B A7B 1M (Scream M5N)** in **Model library** and use the
gateway model ID above. Only one GPU engine runs at a time.

## Updating metadata on an existing installation

The one-time installer refuses an existing `scream-m5n` entry. On
installations that still use the legacy gateway model ID, run
[Renaming the legacy gateway model ID](#renaming-the-legacy-gateway-model-id)
first. To refresh the dashboard static label and the sealed host-agent
`model_label`, `serving_profile` and pinned unit digest after a profile or
unit change, stage and run the metadata updater as root:

```bash
scp deploy/update-m5n-metadata.py \
   ~/inference/m5n-metadata-update/update-m5n-metadata.py
sudo python3 /home/trav/inference/m5n-metadata-update/update-m5n-metadata.py
```

It validates the trav-owned profile and unit, re-pins any managed unit file
whose digest drifted since the agent last started (reporting each name),
builds a static-label-only dashboard image, restarts only the engine agent and
dashboard container, and leaves the M5N engine, gateway and other engines
running. It writes backups and a `result.json` under `/opt/p100-lab-m5n1m-*`
and restores the prior configuration on failure.

## Renaming the legacy gateway model ID

Installations created before the 1M rename use the legacy gateway model ID
`scream-m5n-nemochonk-nano-95b-a7b-256k`. To rename it to
`scream-m5n-nemochonk-nano-95b-a7b-1m` in the engine profile, user unit,
sealed host agent and gateway, stage and run the alias updater as root:

```bash
scp deploy/update-m5n-alias.py \
   ~/inference/m5n-alias-update/update-m5n-alias.py
sudo python3 /home/trav/inference/m5n-alias-update/update-m5n-alias.py
```

It validates the existing 1M profile, unit, agent entry and gateway route,
writes backups and `result.json` under `/opt/p100-lab-m5n-alias-*`, restarts
the M5N engine, engine agent and gateway, verifies the new ID at the upstream,
gateway and dashboard, and restores the prior configuration on failure.
Clients that pin the legacy model ID must be updated to the new ID.

## Context limit and memory tradeoff

The host profile uses the model's full 1,048,576-token limit. The current
engine (`M5N_KVGROW`, `M5N_KVRAM`) takes context memory only as the
conversation grows: a short conversation keeps about 54 % of experts in VRAM
whatever `-c` says, and past 128K the K/V rows move to page-locked RAM
(10 KiB per position on each card before that; 2 KiB on the cards and 8 KiB
of RAM after). Upstream measurements at 125 W with the current Q8_0
dense-weight upload:

| Conversation length | Experts in VRAM | Upstream measured |
|---:|---:|---:|
| up to 4K | 53 % | ~104 tok/s code; 105 tok/s over 14 short tasks |
| 33K | 52 % | 33,577 tokens read at 1,540 tok/s, then 77 tok/s writing |
| 224K | 50 % | 223,936 tokens read at 1,365 tok/s, then 91 tok/s writing |
| 466K | 48 % | 465,811 tokens read at 1,145 tok/s, then 85 tok/s writing |
| 734K | 46 % | 733,780 tokens read at 1,007 tok/s, then 79 tok/s writing |
| 1M | 43 % | 1,037,421 tokens read at 883 tok/s, then 75 tok/s |

`-c` accepts 8,192 to 1,048,576 positions. The RAM for the rows is set aside
at load when `-c` is above 128K: 2.1 GB at 256K, 4.3 at 512K, 6.4 at 768K and
8.6 at 1M. `M5N_KVRAM=0` keeps the K/V rows on the cards; `M5N_KVGROW=0` sets
the whole context aside at load, as before 23 December. `M5N_PARK_MIB`
(default 8 GB) lets other conversations wait in RAM and resume where they
stopped.

## Context-size sweep on this host

Measured 27 December 2026 on `p100-inference-server` with the production
profile environment (`M5N_Q8_W=1`, `M5N_READ_POWER=0`, `MemoryMax=64G` at the
time of the sweep) and a
fresh engine load per `-c` setting. Coding-suite and cold-depth throughput,
prefill and TTFT stayed within run-to-run noise from 256K through 1M, and all
shared test outputs had identical content and reasoning SHA-256 hashes. The
1M setting raises the K/V RAM set-aside to 8.6 GB and leaves less cgroup
headroom.

| `-c` | load s | K/V RAM GB | slots empty → full | cgroup peak GiB¹ | MemAvailable at ready GiB |
|---:|---:|---:|---:|---:|---:|
| 262144 | 28.4 | 2.1 | 7,713 → 6,744 | 53.29 | 71.8 |
| 524288 | 29.2 | 4.3 | 7,704 → 6,408 | 58.33 | 69.6 |
| 786432 | 30.1 | 6.4 | 7,695 → 6,073 | 60.35 | 67.6 |
| 1048576 | 30.1 | 8.6 | 7,686 → 5,738 | 62.36 | 65.8 |

¹ cgroup peak during the tests; the 512K-and-above runs included one extra
295,103-token prompt.

| Cold prompt tokens | prefill tok/s range | TTFT s range | reply decode tok/s range |
|---:|---:|---:|---:|
| 4,386 | 1,445–1,451 | 3.18–3.19 | 90.3–91.8 |
| 59,404 | 1,799–1,806 | 33.28–33.42 | 80.2–81.7 |
| 203,653 | 1,650–1,659 | 123.79–124.34 | 71.3–72.4 |
| 295,103 (512K+) | 1,566–1,568 | 189.50–189.74 | 61.4–65.3 |

The full coding suite likewise showed no measurable difference: greedy
short-code decode 118.9–120.6 tok/s, a 34k-token read at 1,812–1,824 tok/s
with 18.89–19.07 s TTFT, and cached short follow-ups at 0.26–0.27 s TTFT.
A 1,037,421-token full-context read was not rerun here; upstream measured
883 tok/s (19.6 min) for that case.

## Concurrent requests on this host

The M5N server accepts multiple HTTP clients at once but serializes
generation: `m5n_server.py` guards the engine with one process-wide lock,
`/props` reports `total_slots: 1`, and queued streaming requests wait while
receiving SSE keepalive comments every 15 seconds (a disconnected client
stops its queued or running request). The engine's generic batch-slot hooks
(`--batch` / `BGEN`) are not implemented by M5N, so simultaneous decoding is
not available. Other conversations can be parked in RAM (`M5N_PARK_MIB`,
8 GiB default) between requests, but they do not run in parallel.

Measured 27 December 2026 on this host with N simultaneous streaming
requests per batch, each a distinct fresh conversation of about 1,300 prompt
tokens and 16 output tokens (`temperature: 0`, production environment, fresh
engine load per `-c`). Wall time is for the whole batch; TTFT is measured
from simultaneous dispatch at 1M:

| N | wall 128K | wall 256K | wall 512K | wall 768K | wall 1M | TTFT median / max 1M | max HTTP in-flight | max streaming |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 2 | 3.00 | 3.01 | 3.01 | 3.00 | 3.01 | 2.21 / 2.84 | 2 | 1 |
| 4 | 5.06 | 5.08 | 5.10 | 5.08 | 5.10 | 3.02 / 4.93 | 4 | 1 |
| 6 | 7.58 | 7.61 | 7.64 | 7.60 | 7.64 | 4.29 / 7.47 | 6 | 1 |
| 8 | 10.11 | 10.15 | 10.18 | 10.14 | 10.18 | 5.56 / 10.01 | 8 | 1 |
| 10 | 12.61 | 12.66 | 12.74 | 12.65 | 12.70 | 6.82 / 12.53 | 10 | 1 |
| 12 | 15.15 | 15.21 | 15.28 | 15.20 | 15.27 | 8.11 / 15.11 | 12 | 1 |
| 14 | 17.64 | 17.72 | 17.81 | 17.72 | 17.78 | 9.37 / 17.61 | 14 | 1 |
| 16 | 20.14 | 20.22 | 20.31 | 20.20 | 20.28 | 10.60 / 20.11 | 16 | 1 |
| 18 | 22.61 | 22.71 | 22.84 | 22.68 | 22.80 | 11.92 / 22.63 | 18 | 1 |
| 20 | 24.97 | 25.08 | 25.22 | 25.05 | 25.17 | 13.06 / 25.00 | 20 | 1 |

- No requests failed (550 requests total). Every batch had at most one
  request streaming tokens; the other N-1 were queued in-flight.
- Batch wall time grew linearly with N (about 1.26 s per request from N=4
  through 20 at 1M). Changing `-c` from 128K to 1M changed wall time by at
  most 1.1 % and TTFT by at most 0.26 s across the whole matrix.
- Per-request engine decode held at 86.8–87.8 tok/s and active prefill at
  about 1,220–1,233 tok/s regardless of N or `-c`; aggregate wall throughput
  at N=20 was only 12.7 decode tok/s (16-token replies) and 0.79 requests/s.
- Queue order is not FIFO: the first-token order differed from dispatch order
  in 49 of 50 batches because waiting threads race for the process lock.
- With fresh distinct conversations, the 8 GiB parking pool filled to about
  8.5 GB (81 conversations at ~1,315 tokens each, about 105 MB each), evicted
  28 older conversations per context, and never reused a parked conversation
  during the same batch. At 1M the engine cgroup was 55.3 GiB at ready and
  peaked at 63.3 GiB against its 64 GiB `MemoryMax`, leaving about 0.7 GiB
  headroom under this workload. A single near-1M conversation's K/V rows
  alone are about 10 GB, which exceeds the parking pool.
- For each N and request prompt, content, reasoning and finish hashes were
  identical at all five `-c` settings.

**MemoryMax update (28 December 2026):** the production unit now sets
`MemoryMax=92G`, raised from 64G. The measurements above were taken with
64G; 1M-context sessions with parked conversations reached the 64G cgroup
cap and were OOM-killed, so the unit now leaves 28 GiB more headroom.

## Port to 4a598d5 (upstream 31 December 2026; deployed 1 January 2027)

Production runs upstream `4a598d5dc6ad301580410004aec8bd713bc29b39` with the
three lab patches. The pinned tree brings the upstream 29–31 December M5N work:
404 Engine-style writing kernels, joined launches, batched window attention,
private expert pages, the `M5N_COLD` expert-retention policy, and
processor-computed missing experts (`M5N_CPU`). This host has no AVX-512, so
the measurements below initially ran with `M5N_CPU` disabled; the AVX2 patch
section below enables the processor path on this host.

Measured 1 January 2027 with the 1M profile, `M5N_Q8_W=1`, `M5N_MTP=0`,
`M5N_SHORT=0`, production server defaults and three fresh loads per build.
After the third P100 was installed, GPU1 and GPU2 trained at PCIe Gen3 x8, so
both builds were measured on that x8 pair:

| Test | Old `5d92a633`, x8 | Ported `4a598d5`, x8 | Change |
|---|---:|---:|---:|
| Short code, greedy decode (tok/s) | 104.0 | **118.6** | +14.1 % |
| Short code, sampled decode (tok/s) | 104.8 | **130.6** | +24.7 % |
| Edit whole file, prefill (tok/s) | 762.7 | 777.8 | +2.0 % |
| Edit whole file, decode (tok/s) | 189.0 | **246.9** | +30.6 % |
| Edit tool, multi-turn decode (tok/s) | 104.1 | **120.2** | +15.5 % |
| 34k read, prefill (tok/s) | 1,747.5 | 1,739.6 | −0.5 % |
| 34k read, reply decode (tok/s) | 61.36 | **67.43** | +9.9 % |
| Benchmark suite wall (s) | 51.55 | **47.81** | −7.3 % |

Greedy, edit and long-read content/reasoning hashes stayed identical, and
both edit tests passed; `short_code_sampled` changed because upstream
`Q4E_COUPLE=1` couples sampled noise with draft predictions (same
probabilities, different words for a fixed seed). The whole suite improved
7.3 % on x8, but prefill and long-context decode remain x8-limited; moving
the third card to `PCIE_3` to restore two x16 links is still the next
hardware step.

## MTP head, VRAM reserve and suffix prompts (1 January 2027)

The Unsloth upload has no MTP block; ggml-org's re-upload ships the MTP head
as its own `mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf` (3,530,462,432 B,
sha256 `36ce093d…`). `prepare-m5n.sh` fetches and verifies it into the models
directory and links it as `mtp-<model file name>.gguf`, which `mtp_beside`
in `m5n.cu` finds without an environment override. `run_server.sh` now
defaults `M5N_MTP=1`; with `M5N_MTP_TOKENS=serve/mtp_tokens.bin` the engine
loads the head and verifies every draft in a window (exact outputs). It also
defaults `M5N_VRAM_FREE=512`: the MTP head adds 0.16 GiB of dense weights and
its own expert halves in the shared cache, which cost 105 of 7676 expert
slots per card; the smaller reserve buys 243 slots back (7814 total, +138
over the pre-MTP production build). `M5N_SHORT` stays 0.

Measured 1 January 2027 with the production build and 3-run fresh-load
baseline (`results/avx2/production-avx2-run1..3.json`), `MTP` = the MTP head
alone (3 runs), `MTP+VF512` = the same with `M5N_VRAM_FREE=512` (2 runs):

| Test | Baseline (`M5N_MTP=0`, 900 MiB) | MTP | MTP+VF512 |
|---|---:|---:|---:|
| Short code greedy decode (tok/s) | 122.6 | 164.9 | **172.9** |
| Short code greedy wall (s) | 5.93 | 4.85 | **4.69** |
| Short code sampled decode (tok/s) | 136.2 | 185.4 | **191.4** |
| Edit whole file prefill (tok/s) | 786.4 | 747.3 | **776.1** |
| Edit whole file decode (tok/s) | 268.6 | 263.3 | **271.7** |
| Edit whole file wall (s) | 6.32 | 6.49 | **6.27** |
| Edit tool wall (s) | 4.40 | 4.29 | **4.13** |
| Long read (34k) prefill (tok/s) | 1796.2 | 1791.3 | 1783.1 |
| Long read reply decode (tok/s) | 74.1 | 81.1 | **83.2** |
| Long follow-up small decode (tok/s) | 122.2 | 144.9 | **153.4** |
| Long follow-up small wall (s) | 0.843 | 0.777 | **0.720** |
| Long follow-up 4k prefill (tok/s) | 1227.1 | 1188.2 | **1224.0** |
| Long follow-up 4k wall (s) | 4.74 | 4.87 | **4.72** |

All 14 MTP+VF512 runs' 7-test content/reasoning/final-file hashes matched the
baseline exactly, as did the 21 MTP-only hashes (3 runs). Expert slots:
7676 baseline, 7571 MTP alone, **7814 MTP+VF512** per card (54.5 % empty
context, 40.9 % full). The MTP head drafts from 65,536 common tokens; in the
short-code greedy test it stood 289/371 drafts (78 %) and raised decode from
122.6 to ~173 tok/s.

**Suffix protocol and in-place token parsing** (`deploy/scream-m5n-local.patch`,
`q4e_serve.cpp` / `m5n_server.py`): `parse_ids_csv` replaces
`split_commas` + `strtoll` per token (4.6 ms for 34k ids, 10.9 ms for 100k
before). The server now sends `GENP <max_new> rid=<n> base=<rid> nbase=<n>
<suffix ids>` when a prompt extends one already sent under `rid`: the engine
keeps the last 8 prompts' ids (≤4M ids) and reconstructs the prefix; the
server falls back to a full `GEN` (and the engine answers `ERR GENP: unknown
base`) if the base was evicted. Server request logs mark such requests
`GENP`. `H.disable_nagle_algorithm = True` avoids Nagle/delayed-ACK stalls on
SSE events. Measured on a live request: tokenization of the appended suffix
stays 2–10 ms; the engine's prompt-line parse is no longer linear in the whole
prompt.

**Prompt embedding dequantisation** (`m5n.cu` `run_group`/`set_chunk_emb`):
the host's Q8_0 token-table widening (`emb_f32`, measured 5.8 µs/token
single-threaded = 142 ms for a 24,576-token group) now runs over the existing
`parallel_rows` pool; 24k tokens fill in ~34 ms on 8 threads. This is
bit-identical (same values, disjoint rows).

**CPU-split prefill was rejected**: computing missing prefill experts on the
host CPU would mix f32 host expert arithmetic into the FP16 prefill path
(`k_moe_up64l`/`k_moe_dns` accumulate in `__hfma2` half2 chains). A probe with
`M5N_PF_MOEH=0` (f32 prompt experts in the same FP16 read) changed
`short_code_greedy` content/reasoning hashes (`7c975686/793a438e` →
`21f29a51/02fbd9f2`) and `long_read` reasoning (`cb52a671` → `307b12c9`), so
any mixed-precision prefill path would break the exact-output guarantee this
lab tests; it is not enabled. The bit-exact prefill parallel work shipped is
the host embedding dequantisation above.

**Deployment (1 January 2027):** production was rebuilt from the updated
three patches (build id
`4a598d5dc6ad301580410004aec8bd713bc29b39-5c7ac22a12ff22f3`, engine sha256
`ae39ca0975d17341be97a99afbdd4e385d384fa089b8781dc3d45195d2da2d1b`), the MTP
file was installed in the models directory and linked beside the model, and
the unit was restarted. Startup logged `the MTP layer from … when the model
lacks one`, `the MTP head drafts from 65536 common tokens`, `7814 expert
slots` per card, the `30720 of 30720` CPU self-test on both cards and `drafts
in windows of up to 4 tokens: from the conversation and from the MTP head`.
A full live suite run then matched all seven baseline output hashes and logged
`GENP` on all four follow-up requests (172.5 tok/s short-code greedy decode,
192.3 sampled, 270.5 edit decode, 1801.7 tok/s 34k prefill, 0.74 s small
follow-up wall); the service was left active, loaded and advertised available
by the gateway.

## AVX2 CPU experts (fork branch `m5n-avx2`, 1 January 2027)

The host Xeon E5-2698 v4 has AVX2, FMA and BMI2 but no AVX-512, so the
upstream `M5N_CPU` path stays off on an unpatched tree. The fork branch
[`m5n-avx2`](https://github.com/sivartydrup/Scream-P100/tree/m5n-avx2)
adds an AVX2 implementation of
`engine-m5n/src/m5n_cpu.cpp`, built only with `AVX2=1` (the default build is
unchanged AVX-512), and uses 9 threads a card for `M5N_CPU=auto` on an AVX2
build (5 unchanged on AVX-512). The default `m5n_cpu.o` is byte-identical to
upstream with g++-13, and on this host the default build logs `no AVX-512`
and keeps the experts on PCIe. The AVX2 startup self-test passed with
30,720 of 30,720 numbers matching each card's bits on every run. The patch
applies cleanly to `4a598d5` and a clean worktree built with `AVX2=1`. It was
deployed on production as `deploy/scream-m5n-avx2.patch` on top of the two
lab patches until 2 January 2027, when upstream 60811b0's native AVX2 support
replaced it and the patch was removed (see Port to 60811b0 below).

**Fork branches (2 January 2027):** `m5n-avx2` is back to its AVX2-only
commit (`9f641ed8d4` on `4a598d5`); the extra consolidated commit was
removed. The work of 1–2 January lives instead on the new branch
[`m5n-mtp-genp-embed`](https://github.com/sivartydrup/Scream-P100/tree/m5n-mtp-genp-embed)
off fork `main` (`372df47`), with three commits: `a2aa6c6` (`M5N_VRAM_FREE=512`
default), `6b62f83` (parallel host embedding dequantisation) and `9d193ef3`
(GENP suffix prompts, in-place token-id parsing, full-GEN fallback, Nagle
disabled, GENP request-log marker). It changes only five files
(`run_server.sh`, `m5n.cu`, `q4e_serve.cpp/.hpp`, `m5n_server.py`) and does
not carry the previously deployed AVX2 patch, tokenizer/Q8_0 lab patch, or
`/v1/models` status patch. Its engine builds on p100 (sha256
`c2f21a90…`); a transient server off that tree loaded the MTP head and logged
`GENP` for both an identical prompt and an extended conversation (778 reused
+ 202 suffix read), with production restored active afterwards. At the time of
those 1 January measurements the deployed production build came from
`4a598d5` plus the three lab patches (`ae39ca09…`); it was superseded by
`60811b0` below. qhead stays separate on `m5n-qhead`.

Measured 1 January 2027 on the deployed production unit (GPU0+1 pair, PCIe
x16 + x8) with the 1M profile, `M5N_Q8_W=1`, `M5N_MTP=0`, `M5N_SHORT=0`,
`M5N_CPU=auto` (9 threads a card) and three fresh loads on port 8093, against
the production `4a598d5` + lab patches build (CPU path off) measured with the
same protocol:

| Test | Production `4a598d5` x16+x8 | Production AVX2 x16+x8 (3 runs) | Change |
|---|---:|---:|---:|
| Short code, greedy decode (tok/s) | 119.74 | **122.60** | +2.4 % |
| Short code, sampled decode (tok/s) | 131.39 | **136.24** | +3.7 % |
| Edit whole file, prefill (tok/s) | 785.74 | **786.44** | +0.1 % |
| Edit whole file, decode (tok/s) | 253.45 | **268.63** | +6.0 % |
| Edit tool, multi-turn decode (tok/s) | 121.34 | **130.16** | +7.3 % |
| Edit tool, total wall (s) | 4.57 | **4.40** | −3.8 % |
| 34k read, prefill (tok/s) | 1,797.97 | **1,796.21** | −0.1 % |
| 34k read, reply decode (tok/s) | 67.80 | **74.11** | +9.3 % |
| Cached short follow-up, decode (tok/s) | 117.78 | **122.17** | +3.7 % |
| 4k follow-up, decode (tok/s) | 73.35 | **80.99** | +10.4 % |
| Benchmark suite wall (s) | 46.66 | **45.81** | −1.8 % |

All 13 content/reasoning SHA-256 hashes and the edit-tool final file SHA-256
matched the production baseline on all three production runs; both edit
compile/run checks passed (`ok=true`). The earlier three staged AVX2 runs
measured 45.58 s suite wall, and their per-test means stayed within 1.6 % of
the deployed production means on every test, confirming the staging results.
For reference, the earlier ported `4a598d5` x8/x8 baseline measured 47.81 s
suite wall, 246.9 tok/s edit decode and 67.43 tok/s 34k reply decode, so AVX2
lifts the mixed pair across all tests and extends its lead over x8.

The one-run tuning screen showed 5 threads a card was too few (edit decode
248.9, tool 121.0, 34k reply 67.45, suite 46.80 s); 7 threads (265.5, 130.8,
73.34, 45.66 s) and 9 threads (268.5, 130.4, 74.14, 45.70 s) were close, so
`auto` uses 9 on this 10-core-per-card split (capped to the card's cores minus
one). `M5N_CPU_SLOW=0` and `M5N_CPU_BUS=0` raised 34k reply decode to
74.6–78.2 tok/s in the screen, with tool decode 128.6–129.2 tok/s and suite
wall 45.66–45.85 s, within noise of the defaults; they remain optional knobs.
**Production deployment (1 January 2027):** `deploy/scream-m5n-avx2.patch` was
applied on the production checkout and the engine rebuilt with `AVX2=1`
(`M5N_CPU AVX2`); `engine-m5n/m5n` SHA-256
`76e599bfbede583c36cb16b09dfcaa5ecd88edfed5e704eca40911de65e29eeb`, build id
`4a598d5dc6ad301580410004aec8bd713bc29b39-fe827ab0ecde92ed`; the old build is
backed up at `~/inference/scream-m5n-prod-backup-avx2-optin2-20270101T050830Z`.
On restart both cards' CPU self-tests passed (111 and 128 us a half, 9 threads,
`30720 of 30720 numbers with the card's bits`), `/health` returned 200, the model
reported `loaded`, and the gateway advertised it available. A full three-load
benchmark of the deployed production unit then confirmed the figures above
and matched all baseline hashes; the service was left freshly restarted,
active, `loaded`, and advertised available by the gateway. This AVX2 patch
was retired on 2 January 2027 in favour of upstream's native AVX2 support.

## Port to 60811b0 (upstream 1 January 2027; deployed 2 January 2027)

Production runs upstream `60811b04590bacb99dd10db60dc3b09c86c4d71e` with two
patches (`scream-m5n-unsloth.patch`, `scream-m5n-local.patch`), built with
`AVX2=1`. `scream-m5n-avx2.patch` is retired and removed: upstream 60811b0
includes its own AVX2 implementation, and `M5N_CPU=9` in the local
`run_server.sh` keeps the 9-thread setting this host measured faster than
upstream's auto (5 threads). Upstream 60811b0 also includes the MTP default,
monitor and Strata web UI, the server drain fix, and the shared build probe.

Measured 2 January 2027 on `p100-inference-server` with the 1M profile and
fresh engine loads per run (three runs per stage; two for auto threads). The
frozen coding suite is the same as below (`--nonce upgrade-v1`, 34,013-token
read). Baseline is the previous production `4a598d5` plus its three patches;
unpatched 60811b0 ran with the same lab settings (`M5N_CPU=9`, `M5N_SHORT=0`)
and upstream's default `M5N_VRAM_FREE=900`, while patched 60811b0 used the
lab default `512` (tuned for the Q8_0 dense weights).

| Test (tok/s unless noted) | Baseline `4a598d5` + 3 patches, 9 threads | 60811b0 unpatched, 9 threads | 60811b0 + 2 lab patches, 9 threads | 60811b0 + 2 lab patches, auto 5 threads |
|---|---:|---:|---:|---:|
| Dense weights / expert slots per card | 2.64 GiB / 7,814 | 4.58 GiB / 6,282 | **2.64 GiB / 7,814** | 2.64 GiB / 7,814 |
| Short code, greedy decode | **172.4** | 87.1 | 168.0 | 169.3 |
| Short code, sampled decode | 191.5 | 100.7 | **191.5** | 190.1 |
| Edit whole file, prefill | 767.5 | 626.2 | **770.0** | 769.1 |
| Edit whole file, decode | 271.8 | 143.2 | **272.2** | 265.5 |
| Edit tool, total wall (s) | 4.21 | 7.20 | **4.15** | 4.19 |
| 34k read, prefill | **1,809.5** | 1,750.4 | 1,807.3 | 1,807.2 |
| 34k read, reply decode | **82.9** | 48.2 | 80.7 | 80.3 |
| Cached short follow-up wall (s) | 0.73 | 1.30 | **0.72** | 0.73 |
| 4k follow-up, prefill | 1,202.1 | 1,125.7 | **1,249.8** | 1,216.4 |
| 4k follow-up, decode | 85.5 | 49.8 | **86.1** | 85.2 |
| Benchmark suite wall (s) | 43.07 | 58.21 | **42.92** | 43.24 |

**Patch verdict:** the local patch is still needed. Without it, the Unsloth
upload's BF16 dense weights double to 4.58 GiB and 1,532 fewer expert slots
fit, cutting short-code decode from 168.0 to 87.1 tok/s and edit decode from
272.2 to 143.2 tok/s, while the cached short follow-up grows from 0.72 to
1.30 s and suite wall from 42.9 to 58.2 s. The unsloth status patch is also
still needed: upstream 60811b0 `/v1/models` still omits `status`. The AVX2
patch is not needed: upstream now implements AVX2 (its `auto` uses 5 threads);
the local patch keeps 9 threads, which measured 2.5 % faster on edit decode
and 0.7 % faster on suite wall.

All deterministic content/reasoning hashes matched between old production and
patched 60811b0, and both edit compile/run checks passed. Unpatched 60811b0
changed the short-code and cached-follow-up hashes (BF16 dense weights versus
the Q8_0 path); whole-file edit and 34k-read hashes matched.

**Deployment (2 January 2027):** checkout `60811b0` with the unsloth and local
patches, build id `60811b04590bacb99dd10db60dc3b09c86c4d71e-8889b3307bba163c`,
engine sha256 `c272863cb3f77d5df9f9b67a0bd754834b5ab1f503dc9cd9ebc48c6988352f1e`.
The previous `4a598d5` build, patches and unit are backed up at
`~/inference/scream-m5n-prod-backup-20270102`; service is active and the
gateway advertises the model available. Direct smoke on the production service
passed `/health`, `/v1/models` (`loaded`), non-streaming chat (`4`) and
streaming (`[DONE]`), and both cards passed the `30720 of 30720` CPU self-test.
The local patch's `run_server.sh` defaults `M5N_CPU=9`, `M5N_SHORT=0` and
`M5N_VRAM_FREE=512`; the unit example no longer sets `M5N_MTP=0`.

## Upgrade to 5d92a633 (29 December 2026)

Measured on `p100-inference-server` with the 1M profile, `M5N_Q8_W=1`,
`M5N_MTP=0`, and a fresh engine load per stage. The frozen benchmark corpus
is 102,022 characters / 34,013 tokens; each stage ran the same deterministic
prompts (`--nonce upgrade-v1`). Baseline is the live `dcf333f` build with the
lab's local patch; `upstream` is clean `5d92a633` (BF16 dense, since the Q8_W
option is a lab patch); `final` is `5d92a633` with both lab patches.

| Test (tok/s unless noted) | Baseline `dcf333f` | Upstream `5d92a633` clean | Upstream + lab server patch | Final `5d92a633` + lab patches | Final, `M5N_SHORT=0` |
|---|---:|---:|---:|---:|---:|
| Short code, greedy decode | 120.0 | 90.7 | 90.5 | 116.8 | **120.2** |
| Short code, sampled decode | 127.5 | 91.8 | 91.7 | 125.9 | 123.2 |
| Edit whole file, decode | 199.9 | 151.8 | 151.8 | 190.7 | **214.5** |
| Edit tool, decode (`tok_s`) | 114.6 | 89.9 | 89.8 | 120.0 | **125.5** |
| 34k read, prefill | 1,815.5 | 1,979.7 | 1,977.0 | 1,982.7 | **1,984.1** |
| 34k read, reply decode | 82.2 | 66.8 | 65.9 | 85.0 | **84.5** |
| Cached short follow-up, prefill | 202.1 | 212.8 | 212.0 | 332.8 | 217.9 |
| 4k follow-up, prefill | 1,517.5 | 1,462.2 | 1,461.0 | 1,514.2 | **1,522.2** |
| 4k follow-up, decode | 85.3 | 73.7 | 73.0 | 87.5 | **94.5** |

The final stage repeats reproduced within ~0.5 % (two full runs with the
improved server piece cache). Edit-tool and whole-file tests passed their
compile/run checks in every stage; edit-whole-file content/reasoning hashes
were identical across all stages (`f7ddadb7` / `1c7c6e87`). The short-code
benchmark hits its 512-token cap before the code snippet finishes and is not
compiled; its greedy output hash differs between the old and upgraded engine,
so that hash is informational rather than a correctness gate. The compile/run
gates (`edit_whole_file`, `edit_tool`) passed in every stage.

`M5N_SHORT=7` (the upstream default) makes short reads faster (77-token
prompt 0.92 s -> 0.67 s; cached small follow-up 0.19 s -> 0.12 s) but leaves
the next long request's expert cache in a state that slows decode: with the
default, `edit_whole_file` is 190.7 tok/s and the short-code greedy test is
116.8; with `M5N_SHORT=0` they are 214.5 and 120.2 tok/s, while the cached
short follow-up returns to baseline-level 0.79 s. The lab therefore sets
`M5N_SHORT=0` in `run_server.sh` and the unit example. The lab patch's
tokenizer cache keeps the live fork/edit piece cache and gives the same
benchmark hashes as the earlier prefix-only cache.

## Earlier build measurements (20 December 2026)

Measured 20 December 2026 on `p100-inference-server` (2 x Tesla P100 16 GB,
200 W power limit, host governor `schedutil`, `min_perf_pct` 34, MTP off,
`M5N_READ_POWER=0`) on the pre-update build. The upstream numbers are from the
engine README at 125 W with the host CPU at full clock. The upstream-method CLI
numbers below were measured on the earlier 128K profile; the 256K profile
measurements below are pre-update. That 256K profile was then verified
end-to-end again:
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
