# payrun-agent

A small tool-calling agent that plans a Stellar payout run, instrumented with **Sentry Agent Tracing** for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).

Paste a list of `address,amount` lines, and the agent decides which tools to call to turn "pay the three mods 1.5, 2.5 and 1 XLM" into a signed-ready payout preview. Testnet only: nothing is ever sent, signed or broadcast.

## What it does

Three tools, no agent framework:

- `parse_payout_list(text)` merges duplicate addresses and totals the run
- `check_balance(account)` reads a Stellar testnet account and works out the spendable balance after the base reserve
- `build_preview(recipient_count, total_xlm, memo, spendable_xlm)` describes the transaction that would be signed, and refuses if the run does not fit the balance

The loop is a plain function-calling loop: send the request with the tool declarations, run whatever the model asks for, feed the results back, stop when it answers.

## The bug the traces found

`agent.py` ships with two variants, chosen with `AGENT_VARIANT`:

- **v1** — the version as first written. The `parse_payout_list` tool declares `raw_text` while the handler reads `text`, so every parse call fails. Tool results are also echoed back into the conversation twice, and full parsed rows are returned instead of a compact summary.
- **v2** — the fixed version: matching schema, one compact result per tool call.

Running both variants under Sentry Agent Tracing is what made the mismatch visible: the conversation for v1 shows two `tool call rejected: parse_payout_list() got an unexpected keyword argument 'raw_text'` spans, while v2 completes three tool calls with no errors in 949.93ms.

## Instrumentation

Four lines of setup:

```python
sentry_sdk.init(
    dsn=DSN,
    traces_sample_rate=1.0,
)
```

Every tool call runs inside a span with `sentry.op=gen_ai.execute_tool`, the tool name, its arguments and its result. Model calls are captured by Sentry's Google GenAI integration, so the traces carry model calls, tool calls and token usage together.

## Running it

```bash
pip install sentry-sdk google-genai
export SENTRY_DSN=...            # your Sentry project DSN
export GEMINI_API_KEY=...        # Google AI Studio key
export AGENT_VARIANT=v1          # or v2
python3 agent.py "pay the three mods 1.5, 2.5 and 1 XLM"
```

`SOURCE_ACCOUNT` defaults to a Stellar testnet account used for the balance check. No secret keys are used anywhere: the agent only ever produces a preview.

## Write-up

The full write-up, with the Sentry screenshots and what each trace showed, is on DEV: see the post tagged `#sentrychallenge`.
