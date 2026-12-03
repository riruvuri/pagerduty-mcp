"""Scripted demo: drive the MCP server over stdio exactly as an LLM client would,
replaying the tool-call sequence a model would choose for the assignment's
example questions.

    uv run python scripts/demo.py     (token from .env or PAGERDUTY_API_TOKEN)
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import Client, StdioServerParameters

from pagerduty_mcp.server import load_env


def show(title: str, result) -> dict | None:
    print(f"\n{'=' * 80}\n>> {title}\n{'=' * 80}")
    text = result.content[0].text if result.content else ""
    if result.is_error:
        print(f"[tool error -> model reads this and adapts]\n{text}")
        return None
    data = json.loads(text)
    print(json.dumps(data, indent=2)[:2500])
    return data


async def main() -> None:
    load_env()
    if not os.environ.get("PAGERDUTY_API_TOKEN"):
        sys.exit("Set PAGERDUTY_API_TOKEN in .env or the environment first.")
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "pagerduty_mcp.server"], env={**os.environ}
    )
    async with Client(params) as c:
        tools = (await c.list_tools()).tools
        print("Tools advertised to the model:", ", ".join(t.name for t in tools))

        # Q1: "Who's on call for the Payments service right now?"
        # The sample account has no 'Payments' service, so this also shows recovery.
        r = await c.call_tool("who_is_on_call", {"service": "Payments"})
        if show('Q1  who_is_on_call(service="Payments")', r) is None:
            services = show("    recover: list_services()", await c.call_tool("list_services", {}))
            name = services["services"][-1]["name"]
            show(f'    retry: who_is_on_call(service="{name}")',
                 await c.call_tool("who_is_on_call", {"service": name}))

        # Q2: "Are there any open high-urgency incidents, and has anyone acknowledged them?"
        incidents = show('Q2  list_open_incidents(urgency="high")',
                         await c.call_tool("list_open_incidents", {"urgency": "high"}))

        # Q3: "Help me start investigating the newest one."
        if incidents and incidents["incidents"]:
            iid = incidents["incidents"][0]["id"]
            show(f'Q3  get_incident_context(incident="{iid}")',
                 await c.call_tool("get_incident_context", {"incident": iid}))


if __name__ == "__main__":
    asyncio.run(main())
