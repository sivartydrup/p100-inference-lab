# P100 inference gateway

Use the `p100` provider in Oh My Pi. The gateway is available on the lab LAN
at `http://192.168.0.188:8090/v1`. It requires its own inference key, stored
on the server at `~/.config/p100-gateway/gateway-key`.

```yaml
providers:
  p100:
    baseUrl: http://192.168.0.188:8090/v1
    api: openai-completions
    apiKey: P100_INFERENCE_KEY
    discovery:
      type: openai-models-list
    compat:
      streamFirstEventTimeoutMs: 1800000
```

Set the `P100_INFERENCE_KEY` environment variable before starting the client.
The same URL and key work for the configured engines: Kmic, Kmic MoE, Strata,
Scream P100, Scream Q4E, Scream M5N, Scream MG, Scream DS4.1, Inkling 2 Mini,
PXA and qr0n. The gateway lists
configured aliases and context limits from `GET /v1/models`. Each entry's
`available` field indicates whether that alias is currently loaded.
`POST /v1/chat/completions` routes by the request's model ID and passes through
chat completions, tool calls, and streaming events. A configured alias that
is offline returns HTTP 503. Switch dashboard-managed engines in **Engine
services** and wait for **Ready**. The two P100s serve one
engine at a time.
The longer first-event timeout accommodates fresh 256K prompts.

| Engine | Serving profile | Gateway model ID |
| --- | --- | --- |
| Strata | Flash-Next UD-IQ3_XXS, 256K, MTP | `qwen3.8-flash-next-unsloth-ud-iq3_xxs` |
| Scream P100 | Flash-Next GSQ-RCO IQ3_S, 256K, exact routing, MTP and prompt lookup | `scream-flash-next-iq3-s` |
| Scream P100 512K | Same Flash-Next IQ3_S weights, 524,288-token YaRN profile | `scream-flash-next-iq3-s-512k` |
| Scream Q4E 768K | Qwen4 35B A3B UD-Q4_K_XL, 786,432 tokens, embedded MTP and images | `scream-q4e-qwen4-35b-a3b-768k` |
| Scream M5N 256K | Mistral 5 Nano 95B A7B Unsloth UD-Q8_K_XL, 262,144 tokens, images | `scream-m5n-nemochonk-nano-95b-a7b-256k` |
| Scream MG 1M | Muse Glimmer 1.5 30B Q4_K, 1,048,576 tokens, reasoning and images (CPU-encoded) | `scream-mg-muse-glimmer-1.5-30b-1m` |
| Scream DS4.1 512K | DeepSeek V4.1 Flash 1214 GSQ-RCO IQ1_M + Engram, 524,288 tokens, reasoning, text only | `scream-ds41-deepseek-v4.1-flash-512k` |
| Inkling 2 Mini | NVFP4-Q8_0, 256K FP16 KV, DSpark and inline images | `inkling2-mini` |
| Kmic | Existing approved 27B and Flash-Next profiles | `qwen3.8-27b-p100`, `flash-next-fast`, `flash-next-reasoning`, `flash-next-full-context` |
| Kmic MoE | Flash-Next UD-IQ3_XXS, 256K | `flash-next-moe` |
| PXA | Qwen3.8-27B UD-Q6_K, 32K | `pxa-qwen3.8-27b` |
| qr0n | Qwen3.8-27B UD-Q6_K, 32K | `qr0n-qwen3.8-27b` |

Install the backend with its `gateway` extra and use the
[example user unit](../deploy/p100-inference-gateway.service.example). The
gateway's private JSON configuration contains `key_file`, an `upstreams`
mapping keyed by engine with `url` and `key_file`, and a `models` mapping
keyed by alias with `engine`, `name`, `context`, `max_output`, and
`reasoning`, and optional `vision`. Configure fixed local upstream addresses
and keep the key files private. See [Scream P100](SCREAM_P100.md) for the
fixed profile metadata used by Engine services and Model library.

The LAN listener uses HTTP, so the bearer key and request content travel over
the lab's trusted network. For a loopback-only deployment, bind the gateway
to `127.0.0.1` and reach port 8090 through an SSH forward or TLS proxy.

## Dashboard inference activity

The dashboard shows the model confirmed by the host agent, alongside reported
runtime details and default sampling parameters. Fixed profile settings are
labelled as configured values.

The example gateway unit publishes a snapshot of requests routed through the
gateway once per second. Update the gateway installation and user unit, then
reload and restart the user service. With the service running, add
[compose.inference.yaml](../compose.inference.yaml) to the dashboard's Compose
files and set `LAB_INFERENCE_TELEMETRY_DIR` to
`$XDG_RUNTIME_DIR/p100-inference-gateway` when recreating the dashboard. For
an API running directly on the host, set `LAB_INFERENCE_TELEMETRY_FILE` to the
same file supplied to the gateway's `--telemetry-file` option.

The dashboard streams this snapshot through `/api/inference/stream` with
polling fallback. It keeps up to 100 recent outcomes and shows up to 12
in-flight requests. It contains timings and counts only, along with the model
ID and request status. Prefill and generation rates come from engine timings.
Token counts come from the response's usage data when present, with engine
timing counts as a fallback. On compatible engines, streaming clients can
request usage by sending `stream_options.include_usage: true`. Time to first
output is measured at the gateway from forwarding to the first text, reasoning
or tool-call delta. Direct engine calls bypass these request metrics.

## Output limits

`models.<alias>.max_output` is advertised as `limits.max_output_tokens` by
`GET /v1/models`. The gateway forwards a client's output request unchanged;
this metadata is not an enforced request cap. The deployed routes advertise
32,768 output tokens for the Scream P100, 512K, Q4E, M5N and MG aliases, and
65,536 for the DS4.1 alias. Keep the separate agent serving-profile metadata
aligned for client exports. Changing private routes requires restarting only
the gateway, which can interrupt gateway requests; it does not restart the
native engine.

A [credential-free routes example](../deploy/inference-gateway.routes.example.json) records the admitted aliases, output limits and model lifecycle guards. Replace `YOUR_USER`, review paths and ports, and create distinct private key files before use. It contains paths to credentials, never credential values. Fixed model details are in [Scream P100](SCREAM_P100.md), [DS4.1](DS4.md), [Q4E](QWEN4_Q4E.md), [M5N](M5N.md) and [MG](MG.md).
