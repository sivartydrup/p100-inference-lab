# Qwen4 35B A3B on Scream Q4E (separate profile)

**Qwen4 35B A3B 768K (Scream Q4E)** is a fixed, separate profile for the
upstream **q4e** engine. Its engine ID is `scream-q4e`, its user unit is
`p100-lab-scream-q4e.service`, it listens on loopback port 8092 and its
gateway model ID is `scream-q4e-qwen4-35b-a3b-768k`.

Q4E has its own pinned checkout (`~/inference/scream-q4e`), data directory
(`~/inference/scream-q4e-768k`) and unit. Only one GPU engine can run at a
time; the shared GPU guard refuses a start while another engine is active.

## Model note: the ISTA-DASLab GSQ-RCO IQ3_XXS file is not supported

The requested [ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF](https://huggingface.co/ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF)
`IQ3_XXS` build is a standard GGUF, but it is **not uniform IQ3_XXS**.
Its RCO per-tensor allocation mixes IQ1_M (2 tensors), IQ2_S (22),
IQ2_XS (9), IQ2_XXS (11), IQ3_XXS (10), IQ3_S (66), IQ4_XS (20), Q4_K,
Q5_K, Q6_K and Q8_0. Upstream main adds IQ3_XXS gate/up experts (repacked at
load into IQ3_S layout) and IQ3_S/IQ4_XS down experts, so Unsloth UD-Q2_K_XL
loads; the mixed GSQ-RCO file still contains IQ1_* and IQ2_* expert tensors
that q4e has no kernels for and stops with `q4e: no expert kernel for type
...`.

This profile uses the upstream default **Unsloth UD-Q4_K_XL** of
Qwen4-35B-A3B on q4e: both shards and the F16 image projector are in
`~/inference/scream-q4e-768k/models`. The other q4e-supported choices are
UD-Q3_K_XL, UD-Q5_K_XL, the abliterated UD-Q4_K_XL and UD-Q2_K_XL (quality
against llama.cpp not yet measured for UD-Q2_K_XL).

## Host layout

| Item | Path |
|---|---|
| Pinned upstream checkout | `~/inference/scream-q4e` at `dcf333f43ab7d66db6cfccdbd7c0276b69771a1d` |
| q4e binary | `~/inference/scream-q4e/engine-q4e/build/q4e` |
| Profile directory | `~/inference/scream-q4e-768k` |
| Profiles | `profile.json` (four chats) and `profile-one.json` (one chat) |
| Private API key | `~/inference/scream-q4e-768k/inference-key` (mode 600) |
| Models | `~/inference/scream-q4e-768k/models` (UD-Q4_K_XL shards 00001 and 00002, and `mmproj-F16.gguf`) |
| Strata server | `~/inference/scream-q4e-768k/strata-v0.2.9` (v0.2.9 plus `engine-q35/serve_qwen4.py`) |
| Unit | `~/.config/systemd/user/p100-lab-scream-q4e.service` |

`deploy/prepare-q4e.sh` performs the user-owned preparation. It refuses a
different checkout revision, runs the upstream `setup.sh --engine q4e
--quant q4_k_xl` (which downloads and checks any missing UD-Q4_K_XL shards
and projector), creates the private key and sets the profile's model ID,
port 8092 and API key. It does not start or stop the running engine.

## Engine update — 23 December 2026

Upstream main adds the `k_gemm3` read path (`Q4E_PF_G3`, enabled by default;
`Q4E_PF_G3=0` restores the previous bits), measured at +7–10 % reading at
125 W, and fixes the `Q4E_READ_POWER` race when a read starts while the
power limit is being restored. The new read's last bits differ from
`k_gemm`; no lossy switch is introduced. UD-Q3_K_XL remains unchanged and
UD-Q2_K_XL is now loadable.

## Deployment

The user-owned preparation has to finish before the administrator step.
The staged installer is `~/inference/qwen4-q4e-install/install-q4e-host.py`:

```bash
sudo python3 /home/trav/inference/qwen4-q4e-install/install-q4e-host.py
```

The installer:

- validates the profile, key, unit, model and port;
- builds a child dashboard image containing the new engine ID and the
  frontend label, and drops it into the active Compose overlay;
- adds the new engine to the sealed host agent configuration and the
  gateway routes, patches the shared runtime's `ENGINE_IDS`, installs the
  unit and adds it to the GPU guard;
- **waits for the gateway to have no active request and no established
  connection** before restarting the gateway (default 30 minutes,
  `--idle-timeout SECONDS`), so a running inference response is not cut;
- verifies the existing engine states, PIDs, GPU processes, fan broker,
  power policy, other containers and all existing gateway models are
  unchanged; and
- installs the new engine **stopped**, then verifies `/api/engines` and
  `/v1/models`. It never starts an engine.

On failure it restores every changed file, the unit, the overlay and the
previous dashboard container, and restarts the agent/gateway. A private
backup and `failure.txt` are left under `/opt/p100-lab-q4e-<id>/backup`.

## Start and use

Stop the currently running GPU engine from **Engine services**, wait for
both cards to be idle, then start **Qwen4 35B A3B 768K (Scream Q4E)**.
Loading takes several minutes. Wait for **Ready**. Model library then
shows the fixed limits and an Oh My Pi preset for
`scream-q4e-qwen4-35b-a3b-768k` through the gateway on port 8090.

The profile is the upstream four-chat 768K configuration (`--batch 4`,
slot 0 786,432 positions, extra slots 32,768/8,192 positions, MTP and
prompt lookup). Host memory holds the K/V tier, token tables and parked
conversations; the unit is bounded at 64G, as upstream requires 64 GB of
RAM. The model and projector expose text, images and reasoning through the
Strata server API.

Verification on this host is limited to discovery and startup: an
authenticated gateway request, streaming text and an image request are
required before treating the profile as accepted. Measured expectations
and limitations are in the upstream [Q4E guide](https://github.com/Megla123/Scream-P100/blob/dcf333f43ab7d66db6cfccdbd7c0276b69771a1d/docs/Q4E.md).
