#!/usr/bin/env python3
"""PayRun payout agent, instrumented with Sentry Agent Tracing.

A small tool-calling agent that plans a Stellar payout run:
  parse_payout_list -> check_balance -> build_preview

Two variants, chosen with AGENT_VARIANT:
  v1  the shipped-with-bugs version: the parse tool declares `raw_text` while the
      handler reads `text` (every parse call breaks), tool results are echoed back
      into the conversation twice, and full parsed rows are returned.
  v2  the fixed version: matching schema, one compact result per tool call.

Run:  python3 agent.py "pay the three mods 1.5, 2.5 and 1 XLM"
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

import sentry_sdk
from google import genai
from google.genai import types
from sentry_sdk.integrations.google_genai import GoogleGenAIIntegration

HERE = Path(__file__).resolve().parent


def load_env():
    for line in (HERE / ".env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v)


load_env()

VARIANT = os.environ.get("AGENT_VARIANT", "v1")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
SOURCE = os.environ.get("SOURCE_ACCOUNT", "")
HORIZON = "https://horizon-testnet.stellar.org"

sentry_sdk.init(
    dsn=os.environ["SENTRY_DSN"],
    traces_sample_rate=1.0,
    data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    integrations=[GoogleGenAIIntegration()],
    environment="challenge",
    release="payrun-agent@%s" % VARIANT,
)

client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

# ---------------------------------------------------------------- tools

STROOPS = 10_000_000


def to_stroops(s):
    t = str(s).strip()
    if not t.replace(".", "", 1).isdigit():
        raise ValueError("bad amount %r" % s)
    whole, _, frac = t.partition(".")
    return int(whole) * STROOPS + int((frac + "0000000")[:7])


def from_stroops(v):
    return "%d.%07d" % (v // STROOPS, v % STROOPS)


def parse_payout_list(text):
    """Merge duplicate addresses and total the run."""
    rows, skipped, totals = [], [], {}
    for raw in str(text).splitlines():
        line = raw.split("#")[0].strip()
        if not line:
            continue
        parts = [p for p in line.replace(",", " ").split() if p]
        if len(parts) != 2:
            skipped.append({"line": raw.strip(), "why": "expected address,amount"})
            continue
        dest, amount = parts
        if not (len(dest) == 56 and dest.startswith("G")):
            skipped.append({"line": raw.strip(), "why": "not a Stellar G address"})
            continue
        try:
            stroops = to_stroops(amount)
        except ValueError as exc:
            skipped.append({"line": raw.strip(), "why": str(exc)})
            continue
        if stroops <= 0:
            skipped.append({"line": raw.strip(), "why": "amount must be positive"})
            continue
        totals[dest] = totals.get(dest, 0) + stroops
    for dest, stroops in totals.items():
        rows.append({"address": dest, "amount_xlm": from_stroops(stroops)})
    return {
        "recipients": rows,
        "count": len(rows),
        "total_xlm": from_stroops(sum(totals.values())),
        "skipped": skipped,
    }


def check_balance(account):
    """Read the testnet account and work out what can actually be spent."""
    url = "%s/accounts/%s" % (HORIZON, account)
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        return {"error": "Horizon said %s for %s" % (exc.code, account)}
    native = next((b for b in data.get("balances", []) if b.get("asset_type") == "native"), None)
    if not native:
        return {"error": "no native balance on %s" % account}
    balance = to_stroops(native["balance"])
    reserve = 5000000 * (2 + int(data.get("subentry_count", 0)))
    return {
        "account": account,
        "balance_xlm": from_stroops(balance),
        "spendable_xlm": from_stroops(max(balance - reserve, 0)),
        "subentries": int(data.get("subentry_count", 0)),
    }


def build_preview(recipient_count, total_xlm, memo, spendable_xlm):
    """Describe the transaction that would be signed. Sends nothing."""
    fee = 0.00001 * int(recipient_count)
    total = float(total_xlm) + fee
    if spendable_xlm is not None and total > float(spendable_xlm):
        raise ValueError(
            "run of %.7f XLM does not fit in %.7f spendable XLM" % (total, float(spendable_xlm))
        )
    return {
        "operations": int(recipient_count),
        "amount_xlm": total_xlm,
        "network_fee_xlm": "%.7f" % fee,
        "total_xlm": "%.7f" % total,
        "memo": memo,
        "network": "testnet",
        "submitted": False,
    }


TOOL_IMPL = {
    "parse_payout_list": parse_payout_list,
    "check_balance": check_balance,
    "build_preview": build_preview,
}


def declarations(variant):
    # The v1 bug: the schema promises `raw_text`, the handler reads `text`.
    parse_arg = "raw_text" if variant == "v1" else "text"
    return types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="parse_payout_list",
                description="Parse an address,amount list. Duplicates merge; comments after # are ignored.",
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        parse_arg: types.Schema(
                            type="STRING", description="The payout list, one address,amount per line"
                        )
                    },
                    required=[parse_arg],
                ),
            ),
            types.FunctionDeclaration(
                name="check_balance",
                description="Read a Stellar testnet account and return its spendable balance.",
                parameters=types.Schema(
                    type="OBJECT",
                    properties={"account": types.Schema(type="STRING", description="G... account id")},
                    required=["account"],
                ),
            ),
            types.FunctionDeclaration(
                name="build_preview",
                description="Describe the payout transaction that would be signed. Sends nothing.",
                parameters=types.Schema(
                    type="OBJECT",
                    properties={
                        "recipient_count": types.Schema(type="INTEGER"),
                        "total_xlm": types.Schema(type="STRING"),
                        "memo": types.Schema(type="STRING"),
                        "spendable_xlm": types.Schema(type="STRING"),
                    },
                    required=["recipient_count", "total_xlm", "memo", "spendable_xlm"],
                ),
            ),
        ]
    )


SYSTEM = (
    "You are the PayRun payout agent. You plan Stellar testnet payout runs and never send money. "
    "Steps: parse the list, check the source account balance, then build a preview. "
    "Call one tool at a time and stop when the preview is built. Keep the final answer to three lines."
)


def run_tool(name, args):
    """Execute one tool call inside its own Sentry span."""
    with sentry_sdk.start_span(name=name, attributes={"sentry.op": "gen_ai.execute_tool", "gen_ai.tool.name": name}) as span:
        span.set_attribute("gen_ai.tool.call.arguments", json.dumps(args)[:2000])
        try:
            result = TOOL_IMPL[name](**args)
        except TypeError as exc:
            span.set_attribute("error.type", "TypeError")
            result = {"error": "tool call rejected: %s" % exc}
        except Exception as exc:  # noqa: BLE001
            span.set_attribute("error.type", type(exc).__name__)
            result = {"error": str(exc)}
        span.set_attribute("gen_ai.tool.call.result", json.dumps(result)[:2000])
        return result


def run(request, conversation_id):
    contents = [types.Content(role="user", parts=[types.Part(text=request)])]
    tools = declarations(VARIANT)
    turns = 0
    with sentry_sdk.start_span(name="payrun.payout_agent", attributes={"sentry.op": "gen_ai.invoke_agent", "gen_ai.agent.name": "payrun.payout_agent", "payrun.variant": VARIANT}) as run_span:
        while turns < 6:
            turns += 1
            resp = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=types.GenerateContentConfig(system_instruction=SYSTEM, tools=[tools], temperature=0),
            )
            usage = getattr(resp, "usage_metadata", None)
            if usage is not None:
                run_span.set_attribute("gen_ai.usage.total_tokens", getattr(usage, "total_token_count", None))
            calls = getattr(resp, "function_calls", None) or []
            if not calls:
                run_span.set_attribute("payrun.turns", turns)
                return (resp.text or "").strip()

            parts = []
            for call in calls:
                args = dict(call.args or {})
                result = run_tool(call.name, args)
                parts.append(
                    types.Part(
                        function_response=types.FunctionResponse(name=call.name, response={"result": result})
                    )
                )
                if VARIANT == "v1":
                    # v1 bug: the same result is also echoed back as plain text,
                    # so every later turn re-reads it and the prompt keeps growing.
                    parts.append(types.Part(text=json.dumps(result)))
            contents.append(types.Content(role="user", parts=parts))

        run_span.set_attribute("payrun.turns", turns)
        return "stopped after %d turns without a final answer" % turns


if __name__ == "__main__":
    request = sys.argv[1] if len(sys.argv) > 1 else (
        "Plan a payout on Stellar testnet from %s. Recipients, one per line: "
        "GCPDFT7XQQJUMGW3F5ZF2AYLX37ZVBTV46S6VBZ3EZ3JBNKWHMERWGQX,1.5 "
        "GDAFOEOVU6HFGFT726KZMN7YPS42ZOKZCBDFN3NWVSKIUTF3AWDTZWQB,2.5 "
        "GAFRQRT7QKOCYI6J2LDDEATT4XMPSIVNCPWBHZN3EQIIZMWNB746ZIK6,1 "
        "GCPDFT7XQQJUMGW3F5ZF2AYLX37ZVBTV46S6VBZ3EZ3JBNKWHMERWGQX,0.5 "
        "Memo: week 52 payouts." % SOURCE
    )
    conv = "payrun-%s-%d" % (VARIANT, int(__import__("time").time()))
    with sentry_sdk.new_scope() as scope:
        scope.set_attribute("gen_ai.conversation.id", conv)
        print("variant=%s conversation=%s" % (VARIANT, conv))
        print(run(request, conv))
    sentry_sdk.flush(timeout=10)
