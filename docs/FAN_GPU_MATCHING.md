# Fan-to-GPU matching

The lab has three controlled GPU fans and three Tesla P100 GPUs. After moving GPUs, fan headers or cables, the physical fan-to-GPU assignment can change while the PWM channels stay named `fan1`/`fan2`/`fan3`. The Custom curves follow a GPU UUID per channel, so a stale mapping cools the wrong card.

`deploy/match-fan-gpu.py` is the repeatable operator tool that measures the physical pairing again. It is installed root-owned as `/opt/p100-lab-fans-curve-20261126/match-fan-gpu.py`.

The 31 December 2026 run after the fan/GPU rearrangement produced:

| API channel | Hardware | Matched GPU UUID |
| --- | --- | --- |
| `fan1` | IT8792 `it87.2656` fan3 | `GPU-437a35e2-5f03-3599-9e38-e131b8ba11ad` |
| `fan2` | IT8620 `it87.2624` fan2 | `GPU-78f1deb3-caee-af0c-cd4a-b2f986801bac` |
| `fan3` | IT8792 `it87.2656` fan2 | `GPU-72a2ed21-0710-1c2a-380c-1e95908cbbb1` |

## Procedure

Run it with sudo on the Ubuntu host, with the inference engines idle:

```sh
sudo /usr/bin/python3 /opt/p100-lab-fans-curve-20261126/match-fan-gpu.py
```

The host's idle motherboard Auto curve holds the fans around 3,200–4,700 RPM. With the initial ~140 W test workload, that was enough cooling to keep the P100s below the 58°C target indefinitely, so the all-Auto method could never produce a thermal contrast. The default baseline is therefore a low reviewed **Manual PWM 65** state. This is the same floor the measured fan curves already use as their idle point; it gives enough thermal headroom while keeping the fans spinning. `--baseline-mode auto` retains the original all-Auto variant for systems with weaker idle fan speeds.

For each GPU, the script performs:

1. Set every controlled fan channel to the baseline state (Manual PWM 65 by default) through the broker IPC.
2. Heat only that GPU with a bounded mixed FP32/FP64 CUDA workload (about 160 W) until it reaches the target (default 55°C).
3. Stop the workload. With every fan in the baseline state, measure the baseline cooling drop over the test window (default 20 s).
4. Re-heat the same GPU to the same target, stop the workload, set one fan channel to **Full** for the window, and measure its cooling drop. Return that fan to the baseline state.
5. Repeat for every controlled fan, rotating fan order across GPUs, then run the same cycle for every GPU.

The cooling gain of a fan on a GPU is its temperature drop minus that GPU's baseline drop. A one-to-one fan/GPU assignment is chosen to maximize the total gain. The mapping is only applied when the assigned gain and the gap to the next-best fan both clear the confidence thresholds (defaults 0.8°C and 0.5°C).

After a confident result the script backs up `curves.json`, updates only each channel's `gpu_uuid`, validates the result with `lab.fan_curve.load_curves`, restarts `p100-lab-fans.service`, and confirms Custom mode with positive RPM on all three channels. The final state is the normal Custom curves following the matched GPUs.

## Safety

- Fan modes go through the existing root broker IPC; the script never writes sysfs directly and never writes IT8792 fan1 (CPU) or IT8620 fan1.
- The script refuses to start if the broker is in safety override, any controlled fan has zero RPM, GPU compute processes are already running, one fan per GPU cannot be formed, or the curve file does not match the broker channels.
- The workload is pinned to one GPU by UUID. The script aborts if any GPU reaches `--abort-c` (default 68°C), well below the broker's 75°C full-speed cutoff.
- Manual baseline mode uses the reviewed floor PWM 65 (the curve file's minimum calibration point). The broker's manual-mode zero-RPM guard stays active: a stalled fan causes its own Full fallback and the test aborts. `--baseline-pwm` accepts only 1–254.
- On error, interrupt or timeout, the CUDA workload process is stopped and all controlled fans are requested Full. The workload also receives SIGTERM if the parent process dies.
- `--no-apply` performs the measurement and writes the report only, returning the fans to Auto and leaving `curves.json` unchanged.
- The CPU fan's `pwm1_enable` mode is read before and after and must not change.

## Output

Every run writes:

- `/var/tmp/fan-gpu-match-<UTC timestamp>.json`
- `/var/tmp/fan-gpu-match-latest.json`

The report contains the fan channel hardware mapping, GPU inventory, per-trial temperatures and samples, drops, gains, assignment margins, confidence, CPU fan snapshots before/after, and any applied curve backup path. Review it before trusting a marginal result.

## Options

| Option | Default | Meaning |
| --- | ---: | --- |
| `--baseline-mode` | manual | Baseline fan state: `manual` (low PWM) or `auto` |
| `--baseline-pwm` | 65 | Manual baseline duty, 1–254 |
| `--target-c` | 55 | Heat target temperature per trial |
| `--abort-c` | 68 | Hard abort temperature, must stay below 75 |
| `--cool-to-c` | 49 | Temperature to cool back to before each trial |
| `--pulse-seconds` | 20 | Fan-Full measurement window |
| `--heat-timeout` | 150 | Maximum seconds to reach the target per trial |
| `--min-gain-c` | 0.8 | Minimum assigned gain over the baseline |
| `--min-margin-c` | 0.5 | Minimum gap to the next-best fan for the same GPU |
| `--no-baseline` | off | Skip the baseline trial |
| `--no-apply` | off | Report only; return fans to Auto and do not edit curves |
| `--apply-report` | none | Apply the confident mapping from an earlier JSON report without repeating the thermal trials |

The run takes roughly 8–12 minutes for three GPUs and three fans; progress is printed per trial. The workload draws roughly 160 W on a P100; with the Manual PWM 65 baseline the 55°C target is reachable with margin. If a result is not confident, use `--no-apply` with a longer `--pulse-seconds` or repeat the run rather than forcing a mapping. `--probe-auto` sets all controlled fans to Auto, writes `/var/tmp/fan-gpu-match-auto-latest.json` with the live RPM/GPU readings and exits without heating.

If the trial run completes but the apply step or report write is interrupted, `sudo /usr/bin/python3 /opt/p100-lab-fans-curve-20261126/match-fan-gpu.py --apply-report /var/tmp/fan-gpu-match-latest.json` re-validates and applies the saved confident mapping, updates the report with the applied result, and restarts the broker in Custom mode without repeating the thermal run.

The existing broker safety guard remains active throughout (full speed at 75°C, invalid monitoring, or manual-mode zero RPM). The tool's own abort point is intentionally lower.
