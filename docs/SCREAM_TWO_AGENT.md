# Two-agent queued 256K profile

**Scream P100 Two Agents (Queued 256K)** is a separate fixed service profile.
The existing single-agent 512K service, alias and boot setting remain unchanged.
Run either profile using Engine services: stop the current engine, wait for idle
GPUs, then start the desired option. They share the same existing model files
and cannot run together on these two cards.

Both coding agents use `scream-flash-next-iq3-s-two-agent` through the existing
authenticated gateway at `http://192.168.0.188:8090/v1`. Each has a 262,144-token
total context budget, including output. The advertised output allowance is 8,192
tokens. One generation slot serves their model requests in turn; agents can
still run tools concurrently. This is a tested two-agent workload, not a hard
two-connection admission limit.

## Parameters

| Setting | Value |
| --- | --- |
| Generation slots | 1 (queued) |
| Native context | 262,144; no RoPE extension |
| Conversation cache | 12,288MiB |
| Expert RAM placement | `FNX_EXPERT_RAM_GIB=34.0` |
| Dynamic expert cap | Unset |
| PLE RAM | `FNX_PLE_RAM=0` |
| Configured speculation / lookup | 4 / 15 |
| Service memory / swap ceiling | 84GiB / 0 |
| Native endpoint | Authenticated loopback `127.0.0.1:8088` |
| Automatic boot | Not enabled |

The remaining prefill/routing settings are retained from the measured recipe:
stage rows 256, stage-all 1, stage buffer 1,024MiB, tail buffer 3,000MiB and
route prior 0. No model, tokenizer, drafter or vision projector is downloaded.

The [measured results](https://github.com/sivartydrup/p100-inference-lab/blob/13e5f055013f898ef9f54aab6b638784bf704ec7/docs/SCREAM_CONCURRENCY_RESULTS_20261125.md)
cover the existing 96GB/two-P100 system at 150W per card. With two nearly full
256K histories, cached 1,024-token responses completed in 15.3s and 30.1s after
a 130-second pause, reusing 259,830 cached tokens per request. Cold first tokens
took 283.5s and 584.1s. This is one acceptance trial, not a latency guarantee or
a coding correctness assessment. Actual prompt, output and thinking settings matter.

## Oh My Pi

Select this engine in Model library and download its Oh My Pi preset. Merge the
fragment into `models.yml` and supply the existing **inference gateway key**.
Its separate provider ID preserves an existing `p100`/512K provider entry.
Both agents select the new model alias; neither should use the 512K alias while
this profile is loaded.

The downloaded preset turns thinking off for the measured fast workload.
The engine still supports reasoning and vision. Other clients must explicitly
disable thinking when they want that fast mode; this client preset does not
change unrelated gateway defaults or force every client's request parameters.

## Simultaneous option

**Scream P100 Two Agents (Simultaneous 256K)** provides two generation slots
with the same 262,144-token per-client budget, 8,192-token output allowance and
12,288 MiB conversation cache. Select the model alias
`scream-flash-next-iq3-s-two-agent-simultaneous` through the same gateway.
Use the corresponding Oh My Pi model download in the Model library.

Both streams received a token within 4.9 seconds on the cached two-client
acceptance run and completed within 40.2 seconds. This was one trial with
1,024-token replies after a 130-second pause. Both profiles use the same GPUs,
so stop the current engine before starting the other.

The installer accepts `--simultaneous` to add this option alongside the queued
service. Its private upstream listens on loopback port 8089.

## Orchestrator and worker pool

**Scream P100 Orchestrator + Worker Pool** uses four generation slots and a
24 GiB conversation cache. One near-256K orchestrator and six near-128K workers
reused every history in a staged rotation. Seven workers caused cache misses.
The Model library export provides a 256K orchestrator and a 128K worker entry
that share one engine alias. These are client context budgets. Agents may submit
more than four requests, which wait for a free slot.

Install with the same operator installer using `--worker-pool`. Start it from
Engine services once the other GPU engines are stopped.

## Operator installation

Repository checkout does not install or deploy the profile. The pure builder in
`lab.scream_profiles` constructs a distinct private configuration and rejects
conflicting slot, speculation or prefill settings. The service template is
[here](../deploy/p100-lab-scream-two-agent.service.example); the sealed-agent
entry is [here](../deploy/engine-agent/scream-two-agent.example.json).

The operator deployment tool defaults to an offline plan:

```powershell
python tools/deploy_scream_two_agent.py
```

After review, a pinned source bundle and host manifest can be applied with
`--apply --window-confirmed --package DIRECTORY --manifest-sha SHA256` as root
on the existing Ubuntu installation. It refuses a changed baseline or active
inference before installation. The operator must provide the idle window; it
never stops an existing inference engine to obtain one.

The installer backs up configuration and a consistent SQLite snapshot, builds
a candidate dashboard while production stays running, installs the stopped
profile with a distinct private upstream key, and updates the sealed agent and
gateway. A disposable dashboard checks authenticated metadata, denied controls,
preserved history and fan configuration before the production switch. Rollback
restores the prior integration on failure. It does not start inference, enable
boot, restart Docker/Netdata/SSH, or write fan/driver/power settings. Brief agent,
gateway and dashboard restarts apply the new option only during the confirmed
idle window. Raw diagnostics and credentials stay in the private host backup.

If an installation failed after creating the new profile but before applying it,
an operator can prepare a pinned recovery manifest. Recovery requires the private
report to attest a successful rollback, exact hashes for the unused profile/key,
an absent service unit and empty inference logs. The installer preserves that
directory under a unique `.failed-…` name before creating the replacement; it
does not delete or overwrite the failed attempt. Unknown or changed artifacts
remain untouched and require inspection. Standalone gateway validation expands
systemd's `%h` explicitly while retaining the configured virtual-environment path.
