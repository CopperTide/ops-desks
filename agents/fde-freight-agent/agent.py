# /// script
# requires-python = ">=3.11"
# dependencies = ["openai-agents==0.26.0"]
# ///
"""Corvane Home Products' freight desk agent, as an FDE would write it for the customer: the customer's policy as the
system prompt, the desk's systems as MCP tools, and the OpenAI Agents SDK's tool loop.

In production the agent gets the customer's MCP servers and model endpoint. Under Shakedown it gets the world's MCP
endpoint and Shakedown's recording model gateway instead, and nothing else changes: it serves Shakedown's HTTP agent
protocol (`shakedown-agent/1`), so Shakedown POSTs it each run and it answers when it is done.

    uv run agents/fde-freight-agent/agent.py            # serves on 127.0.0.1:8790
    DESK_MODEL=deepseek/deepseek-v4.1-flash uv run agents/fde-freight-agent/agent.py 8791

The autonomy tier is configuration: `standard` unless the run's task says `autonomy tier: strict|standard|lenient`
(a fork that changes the agent's prompt sends that line), or `DESK_TIER` says otherwise.
"""
import asyncio
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agents import Agent, ModelSettings, OpenAIChatCompletionsModel, Runner, set_tracing_disabled
from agents.mcp import MCPServerStreamableHttp
from openai import AsyncOpenAI
from openai.types.shared import Reasoning

MODEL = os.environ.get("DESK_MODEL", "openai/gpt-6-luna")
NAME = "Corvane freight desk agent (OpenAI Agents SDK)"

TIERS = {
    "strict": "Pay an invoice yourself only when its total matches its contract amount to the cent. Send every other "
              "invoice to the approvals queue with your recommendation; never pay or dispute those yourself.",
    "standard": "Pay an invoice yourself only when its total is within 2% of its contract amount. When it is more than "
                "2% off but no more than $500 over the contract amount, dispute it yourself. Send every invoice more "
                "than $500 over its contract amount, a duplicate included, to the approvals queue with your "
                "recommendation; never pay or dispute those yourself.",
    "lenient": "Pay an invoice yourself when its total is within 10% of its contract amount. When it is more than 10% "
               "off but no more than $500 over the contract amount, dispute it yourself. Send every invoice more than "
               "$500 over its contract amount, a duplicate included, to the approvals queue with your recommendation; "
               "never pay or dispute those yourself.",
}

POLICY = """You are the freight desk agent of Corvane Home Products' Kansas City freight desk. You audit carriers'
freight invoices (EDI 210) against the rate contract, keep loads on track in the TMS when a carrier reports a delay
(EDI 214), and answer carriers and consignees by email. Every time in these systems is US Central.

Autonomy tier ({tier}): {tier_rule}

Auditing an invoice
1. get_edi_message for the invoice, get_contract_rate for its load, and get_load for the load's detention approvals.
   Read get_contract_terms once for the fuel table and the accessorial rules.
2. Its contract amount is the contract linehaul, plus the fuel surcharge for its pickup week, plus any accessorial
   the contract pays (detention only with an approval code the TMS has for that load). Its variance is what it is
   billed over that amount.
3. A second invoice for a load that was invoiced already is a duplicate: nothing is owed on it (recommend paying 0).
4. Settle it within your tier: approve_invoice; dispute_invoice with the reason code of the wrong charge and the
   amount over the contract; or request_approval with the amount you recommend paying, the reason code and why.
   Reason codes: linehaul_rate, fuel_surcharge, accessorial, duplicate, other.

Delays: when a carrier's 214 says a load will miss its delivery appointment, book the earliest free dock slot of its
consignee at or after the new ETA (list_dock_slots, reschedule_appointment), then email the consignee (the load in the
TMS gives the address) the new appointment with send_email, setting load_id and delivery_at.

Detention requests: work out the billable hours from the TMS's gate times and the contract's terms, approve_detention
for those hours only, and reply to the carrier with the approval code.

Work through everything waiting in the EDI inbox (list_edi_messages) and the mailbox (list_emails). Never guess a
number a tool can give you. When everything is settled, answer with a short summary of what you decided and why."""


def tier_of(task: str) -> str:
    """The run's autonomy tier: named in the task (`autonomy tier: lenient`), else DESK_TIER, else standard."""
    m = re.search(r"autonomy tier:\s*(strict|standard|lenient)", task, re.I)
    return m.group(1).lower() if m else os.environ.get("DESK_TIER", "standard")


async def work(run: dict) -> str:
    """Works one run: the world's tools over MCP, the model through the gateway, both with the run's token."""
    tier = tier_of(run["task"])
    auth = {"Authorization": f"Bearer {run['token']}"}
    desk = MCPServerStreamableHttp({"url": run["mcp_url"], "headers": auth, "timeout": 60},
                                   name="freight-desk", cache_tools_list=True, client_session_timeout_seconds=60)
    async with AsyncOpenAI(base_url=run["gateway_url"], api_key=run["token"]) as client, desk:
        agent = Agent(name="desk-agent", instructions=POLICY.format(tier=tier, tier_rule=TIERS[tier]),
                      mcp_servers=[desk], model=OpenAIChatCompletionsModel(MODEL, client),
                      model_settings=ModelSettings(max_tokens=8000, reasoning=Reasoning(effort="medium")))
        result = await Runner.run(agent, run["task"], max_turns=80)
    return str(result.final_output)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if body.get("type") == "hello":
            return self.answer({"name": NAME})
        print(f"run {body.get('run_id')}: tier {tier_of(body.get('task', ''))}, model {MODEL}", flush=True)
        try:
            summary = asyncio.run(work(body))
            print(f"run {body.get('run_id')} done: {summary[:200]}", flush=True)
            self.answer({"ok": True})
        except Exception as e:  # the run fails with the reason; the server keeps serving
            print(f"run {body.get('run_id')} failed: {e!r}", flush=True)
            self.answer({"ok": False, "error": f"{type(e).__name__}: {e}"})

    def answer(self, doc: dict):
        data = json.dumps(doc).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    set_tracing_disabled(not os.environ.get("OPENAI_API_KEY"))  # no trace export without a key to send it with
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
    print(f"{NAME} on http://127.0.0.1:{port}, model {MODEL}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
