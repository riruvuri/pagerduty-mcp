"""PagerDuty MCP server: on-call coverage and incident tools for LLM agents.

Run (stdio):   uv run pagerduty-mcp          (token from .env or PAGERDUTY_API_TOKEN)
Run (HTTP):    uv run pagerduty-mcp --transport streamable-http [--host 127.0.0.1] [--port 8000]
Inspect:       npx @modelcontextprotocol/inspector uv run pagerduty-mcp

This module is deliberately thin: it declares tool names, schemas and
descriptions (the part the model actually reads) and maps errors to messages.
All behavior lives in `tools.py`.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal, ParamSpec

from dotenv import find_dotenv, load_dotenv
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from . import tools
from .client import AuthError, NotFoundError, PagerDutyClient, PagerDutyError, RateLimitError

P = ParamSpec("P")

INSTRUCTIONS = """\
Read-only access to a PagerDuty account's on-call coverage and active incidents.

Typical flows:
- "Who is on call for X?" -> who_is_on_call(service="X"). Service names are matched
  case-insensitively and by substring; if the result says the name is ambiguous or
  unknown, use list_services and retry with the exact name or ID.
- "Any open (high-urgency) incidents? Acknowledged?" -> list_open_incidents(urgency="high").
  Each incident has `acknowledged` / `acknowledged_by`, and `counts` summarizes all of them.
- "Help me investigate incident N" -> get_incident_context(incident="N").
Escalation level 1 is the primary responder; higher levels are backups.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


def _to_tool_errors(fn: Callable[P, Awaitable[Any]]) -> Callable[P, Awaitable[Any]]:
    """Convert anticipated failures into ToolError.

    The MCP SDK only shows the model the message of a ToolError; any other
    exception becomes an opaque "Error executing tool". These messages tell the
    model what happened and what it can do about it.
    """

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
        try:
            return await fn(*args, **kwargs)
        except tools.UserFacingError as exc:
            raise ToolError(str(exc)) from exc
        except AuthError as exc:
            raise ToolError(
                f"PagerDuty rejected the request ({exc.status_code}: {exc}). The API token is "
                "invalid or lacks permission; this needs a human to fix configuration, so do not retry."
            ) from exc
        except NotFoundError as exc:
            raise ToolError(f"PagerDuty returned 404 Not Found: {exc}.") from exc
        except RateLimitError as exc:
            raise ToolError("PagerDuty rate limit exceeded even after retries; wait a minute before retrying.") from exc
        except PagerDutyError as exc:
            raise ToolError(f"PagerDuty API error: {exc}. This may be transient; retrying once is reasonable.") from exc

    return wrapper


def create_server(client_factory: Callable[[], PagerDutyClient] | None = None) -> MCPServer:
    """Build the server. Tests inject a factory returning a mocked client."""

    @functools.cache
    def get_client() -> PagerDutyClient:
        # Lazily created so importing / listing tools doesn't require a token.
        if client_factory is not None:
            return client_factory()
        token = os.environ.get("PAGERDUTY_API_TOKEN")
        if not token:
            raise ToolError("PAGERDUTY_API_TOKEN is not set. Add it to the project's .env file or the MCP server's environment.")
        return PagerDutyClient(token, base_url=os.environ.get("PAGERDUTY_API_URL", "https://api.pagerduty.com"))

    mcp = MCPServer(
        "pagerduty",
        instructions=INSTRUCTIONS,
        version="0.1.0",
        log_level=os.environ.get("LOG_LEVEL", "WARNING").upper(),  # type: ignore[arg-type]
    )

    @mcp.tool(annotations=READ_ONLY)
    @_to_tool_errors
    async def list_services(
        query: Annotated[str, Field(description="Optional case-insensitive substring of the service name.")] = "",
    ) -> dict[str, Any]:
        """List PagerDuty services (id, name, status, escalation policy).

        Use this to discover exact service names when a user's name for a service is
        unknown or ambiguous.
        """
        return await tools.list_services(get_client(), query)

    @mcp.tool(annotations=READ_ONLY)
    @_to_tool_errors
    async def who_is_on_call(
        service: Annotated[str, Field(description="Service name (e.g. 'Payments') or PagerDuty service ID.")],
    ) -> dict[str, Any]:
        """Who is on call for a service right now, with how to reach them.

        Returns the people currently on call for the service's escalation policy,
        grouped by escalation level (level 1 = paged first). Each person has
        first_name, last_name, time_zone, and contact_methods grouped into email,
        phone and sms; a contact method with enabled=false will not receive pages.
        """
        return await tools.who_is_on_call(get_client(), service)

    @mcp.tool(annotations=READ_ONLY)
    @_to_tool_errors
    async def list_open_incidents(
        service: Annotated[
            str | None, Field(description="Only incidents for this service (name or ID). Omit for all services.")
        ] = None,
        urgency: Annotated[Literal["high", "low"] | None, Field(description="Filter by urgency.")] = None,
        status: Annotated[
            Literal["triggered", "acknowledged"] | None,
            Field(description="Filter to one open status. Omit for both (all open incidents)."),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Max incidents to return (newest first).")] = 25,
    ) -> dict[str, Any]:
        """List open (triggered or acknowledged) incidents, newest first.

        Each incident includes status, urgency, priority, service, how long it has
        been open, whether it is acknowledged and by whom, and who it is assigned to.
        `counts` summarizes ALL matching open incidents even when the list is limited.
        """
        return await tools.list_open_incidents(get_client(), service, urgency, status, limit)

    @mcp.tool(annotations=READ_ONLY)
    @_to_tool_errors
    async def get_incident_context(
        incident: Annotated[
            str, Field(description="Incident ID (e.g. 'Q1V5DUDCJXCNJT'), incident number (e.g. '6'), or incident URL.")
        ],
    ) -> dict[str, Any]:
        """Everything needed to start investigating one incident, in a single call.

        Returns: incident details and state (acknowledgements, assignees, urgency,
        priority), the affected service and its description, who is currently on
        call for it, the most recent alerts with their payload details, responder
        notes, a chronological timeline, and similar/related incidents when the
        account supports them. Sections that fail to load are listed in `warnings`
        rather than failing the whole call.
        """
        return await tools.get_incident_context(get_client(), incident)

    return mcp


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_env() -> None:
    """Load settings from a .env file into os.environ.

    Looks in the current directory (and its parents), then the project root,
    so it works however the server is launched. Variables already set in the
    environment (e.g. by the MCP client's `env` config) take precedence.
    """
    load_dotenv(find_dotenv(usecwd=True))
    load_dotenv(PROJECT_ROOT / ".env")


def main(argv: list[str] | None = None) -> None:
    load_env()
    parser = argparse.ArgumentParser(prog="pagerduty-mcp", description="PagerDuty MCP server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="stdio (default; the MCP client launches the server) or streamable-http (a long-running HTTP server).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_HOST", "127.0.0.1"),
        help="HTTP bind address (default 127.0.0.1, this machine only).",
    )
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("MCP_PORT", "8000")), help="HTTP port (default 8000)."
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "WARNING"))  # stderr; stdout is the MCP channel for stdio
    server = create_server()
    if args.transport == "streamable-http":
        print(f"PagerDuty MCP server on http://{args.host}:{args.port}/mcp", file=sys.stderr, flush=True)
        server.run("streamable-http", host=args.host, port=args.port)
    else:
        server.run()


if __name__ == "__main__":
    main()
