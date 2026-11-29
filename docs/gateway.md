# Gateway quickstart

How to run the RelayMind gateway by itself and call it from any OpenAI-compatible client. For OpenClaw, start with
the [README](../README.md#install): the starter launch file there needs none of the model setup below.

Before you start, [install RelayMind](../README.md#install). For the local model, install the runtime (llama.cpp)
and download the model (Qwen3-0.6B, about 0.6 GB) as [`models/README.md`](../models/README.md) describes. The local
model is optional: a gateway with only an external model works too (see "Without a local model" below).

## Configure

Copy [`relaymind.example.toml`](../relaymind.example.toml) to
`relaymind.toml`. The example works as it is for the local model and
the demo skills. To add an external model, fill in the
`[external_model]` table (base URL, model name, context limit) and put
the API key in an environment variable, never in the file:

macOS / Linux:

```bash
export RELAYMIND_EXTERNAL_API_KEY="your-provider-key"
```

Windows PowerShell:

```powershell
$env:RELAYMIND_EXTERNAL_API_KEY = "your-provider-key"
```

The limits that bound each run (time, model generations, tool calls)
have defaults. If the local model is slow on your machine, raise them in
the `[budgets]` table; the example file shows the keys, and every run
records the values it used.

Without an external model, a task that needs one ends with a clear
`needs_external` error.

### Without a local model

Leave out the `[local_model]` table and fill in `[external_model]`. The
gateway then picks the skill without a model call (the `example_match`
selector), asks for a missing service name itself, waits for your
approval before a change, and sends every generation to the external
model. Only `auto` and `external_only` can be used. With a local model,
the gateway also checks at startup whether it answers and whether it is
fast enough for the `[budgets]` stage limit; when it is not, one printed
line says so and `auto` uses the external model the same way. Set
`detect = false` in a `[placement]` table to skip that check. Every setting is described in
[`docs/SPECIFICATION.md`](SPECIFICATION.md), section 14.1.

### Loopback HTTP selector

This is managed selection v1: it covers skills only and drives managed runs, not OpenClaw
traffic. For skills and MCP tools, see [guidance](guidance.md).
[RM28](SPECIFICATION.md#41-routing-and-local-autonomy) permits a selector running
in another local process; [section 14.3](SPECIFICATION.md#143-loopback-http-selector-contract-spec-040)
of the specification holds the contract. Start the deterministic standard-library
example in another terminal:

```bash
python scripts/example_selector.py --port 8051
```

Configure its exact identity in the launch file:

```toml
[selection]
chain = [{ transport = "http", name = "example_keyword", version = "1", url = "http://127.0.0.1:8051/select" }, "example_match"]
timeout_seconds = 2
```

The gateway sends one redacted [SelectionRequest](../src/relaymind/selection/schemas/selection_request.v1.json)
and validates the [SelectionResult](../src/relaymind/selection/schemas/selection_result.v1.json).
Only plain `http` loopback endpoints are accepted; credentials, query strings, redirects
and environment proxies are excluded. Configuration needs no selector connection.
Bump the configured version when selector behavior changes. The gateway admits
proposals and retains its permission, identifier, tool and confirmation checks;
a selector never executes a tool or grants permission (RM28).

The keyword example has no model and makes no API calls. It demonstrates the
transport without claiming useful selection accuracy. HTTP attempts and their
nullable model-call self-reports are labeled separately in traces and evaluation;
those reports never verify total external inference cost. The same production
transport can be benchmarked with explicit `--selector-name example_keyword
--selector-version 1`; see [scripts/README.md](../scripts/README.md). The
[87-case keyword HTTP capture](EVIDENCE.md#2026-10-24--m8-keyword-http-selector-apple-m1)
records the actual scores, transport timings and limitations separately from the
built-in selector evidence.

## Start

Start the local runtime as
[`models/README.md`](../models/README.md#start-the-runtime) shows, then
the gateway:

```bash
relaymind serve --config relaymind.toml
```

The gateway checks the configuration first and stops with one clear
message if something is wrong. Then it prints its address and a
one-time token:

```
Serving on http://127.0.0.1:8080
Application token: <token>
```

Every request needs the token. The examples below read it from a shell variable named `RELAYMIND_TOKEN`; that name
is only the examples' choice, and a client may keep the token anywhere. The OpenClaw plugins are different: they
read the token from `RELAYMIND_APP_TOKEN`, as the [README](../README.md#install) sets it.

## Use

For the Python example, install the client SDK separately:

```bash
python -m pip install openai
```

Use the model name `relaymind`, which means "route it for me":

```python
import os
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key=os.environ["RELAYMIND_TOKEN"])
reply = client.chat.completions.create(
    model="relaymind",
    messages=[{"role": "user", "content": "Is staging-api healthy right now?"}],
)
print(reply.choices[0].message.content)
```

Or with curl:

```bash
curl -s http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $RELAYMIND_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "relaymind", "messages": [{"role": "user", "content": "Is staging-api healthy right now?"}]}'
```

- **Choose where it runs** with the header `X-RelayMind-Execution-Mode`:
  `auto` (default), `local_only`, `external_only`, or `parallel_demo` (on the
  managed `relaymind` alias when a parallel workflow is enabled in
  configuration).
- **Missing details** come back as a question; send a new request with
  the answer.
- **Changes** wait for approval in the trace UI; a "yes" in the chat
  is not an approval.
- **See every run** at `http://127.0.0.1:8080/ui` (enter the token).
  The `X-RelayMind-Run-ID` response header names the run.
- **Progress while a streamed request works.** By default the stream
  starts when the run has finished. Set `early_headers = true` in the
  `[performance]` table and a streamed request gets its headers at once,
  with `X-RelayMind-Events-URL` naming the run's event stream (open it with
  the same token to follow the run), then a keep-alive comment while it
  works. No answer text is sent before the answer is ready.
- **Verified live answers.** Set `answer_stream = "live"` in `[performance]`
  to publish eligible managed answer statements as they pass the skill gate.
  A late failure ends the stream without replacement text. Buffered remains
  the default while provider corpus parity is pending; non-streamed chat and
  client-owned calls stay buffered.
- **Fewer round trips.** In the same `[performance]` table,
  `calls_per_generation = "many"` lets the model ask for several read-only
  tools in one step, and `prefetch = true` runs the read-only calls a skill
  declares (when your request names the service) before the model starts.
  Both are off by default; see `relaymind.example.toml` and
  `skills/README.md`.
- **Warm-up at startup.** The gateway prepares the local model before using it.
  With recommendations enabled, lexical service can become available while
  model warm-up continues; local inference readiness stays fenced until it
  finishes. Configure warm-up and detection in `[placement]`; see the
  [launcher reference](SPECIFICATION.md#141-operator-launcher).
