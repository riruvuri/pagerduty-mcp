# PagerDuty MCP Server: On-call & Incident Tools

An [MCP](https://modelcontextprotocol.io) server that lets an LLM agent answer questions about a PagerDuty account's **on-call coverage** and **active incidents**, such as:

- *"Who's on call for the Payments service right now?"*
- *"Are there any open high-urgency incidents, and has anyone acknowledged them?"*
- *"Help me start investigating incident #6."*

It is built on the official MCP Python SDK (v2, `MCPServer`), extending the `list_services` example from the [interview skeleton](https://github.com/PagerDuty/interview-skeleton/tree/main/python_mcp).

## Tools

| Tool | Purpose | Key inputs |
|---|---|---|
| `who_is_on_call` | People currently on call for a service, grouped by escalation level, with **first name, last name, time zone, and email / phone / SMS contact methods** | `service`: name (case-insensitive, partial OK) or ID |
| `list_open_incidents` | Open (triggered + acknowledged) incidents, newest first, with **acknowledged / acknowledged_by**, assignees, urgency, priority, how long each has been open, and summary counts | optional `service`, `urgency` (`high`/`low`), `status`, `limit` |
| `get_incident_context` | One call returning what a responder needs to start investigating: incident state, affected service + description, current on-call, recent alerts with payload details, notes, a chronological timeline, and similar/related incidents | `incident`: ID, number (`6` / `#6`), or incident URL |
| `list_services` | Service discovery, used when a service name is unknown or ambiguous | optional `query` |

All tools are read-only and are annotated `readOnlyHint=true`, so clients can auto-approve them.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). With pip instead, run `pip install -e .` and replace `uv run` with plain commands.

```bash
uv sync
cp .env.example .env               # then set PAGERDUTY_API_TOKEN in .env

uv run pytest                      # 50 offline tests (PagerDuty API mocked)
uv run pytest -m live              # 3 smoke tests against the real API
uv run python scripts/demo.py      # scripted tool-call sequence over stdio
uv run pagerduty-mcp               # run the server (stdio); normally your MCP client launches it
uv run pagerduty-mcp --transport streamable-http --port 8765   # or as an HTTP server at http://127.0.0.1:8765/mcp
```

Settings are read from `.env` in the project root (git-ignored), or the current directory. A variable already set in the environment, for example through an MCP client's `env` config, overrides the value in `.env`. Optional variables: `PAGERDUTY_API_URL` (e.g. `https://api.eu.pagerduty.com` for EU accounts) and `LOG_LEVEL` (default `WARNING`; logs go to stderr because stdout is the MCP channel).

## Connecting it to an LLM

The server speaks MCP over stdio, so any MCP client can launch it.

**Claude Code**

```bash
# The token comes from .env, so no -e flag is needed. --scope user makes the
# server available from any directory (the default, local scope, only loads it
# when you start claude in the directory where you ran this command).
claude mcp add --scope user pagerduty -- \
  uv run --directory /absolute/path/to/pagerduty-mcp pagerduty-mcp
claude "Who's on call for Widget Pro Beta, and are there open high-urgency incidents?"
```

**Claude Desktop / Cursor / other clients:** copy [`.mcp.json.example`](.mcp.json.example) into the client's MCP config (for Claude Desktop, `claude_desktop_config.json`), fill in the path, and restart the client. The `env` block is optional when the token is in `.env`.

**Over HTTP (streamable-http):** start the server yourself, then point the client at its URL. It binds to `127.0.0.1` by default and has no authentication, so don't expose it on a public interface (`--host 0.0.0.0`) as is. `MCP_TRANSPORT`, `MCP_HOST` and `MCP_PORT` can also be set in the environment or `.env`.

```bash
uv run pagerduty-mcp --transport streamable-http --port 8765
claude mcp add --transport http pagerduty-http http://127.0.0.1:8765/mcp
```

**MCP Inspector** (interactive debugging UI):

```bash
npx @modelcontextprotocol/inspector uv run pagerduty-mcp
```

**Verified run:** with the sample account, `claude -p` (Claude Sonnet) used `who_is_on_call` and `list_open_incidents` and answered correctly. Level 1 is Kyle Martinez and Samuel Huang. The model noted that SMS is disabled for both and recommended phone or email instead. It also found one high-urgency incident (#6) that had been open about 23 days and never acknowledged.

### How a model uses the tools

```
User: "Who's on call for Payments?"
 └─ who_is_on_call(service="Payments")
      ├─ found ──────────────► answer with names + contact methods (level 1 = primary)
      ├─ "ambiguous: A, B" ──► ask the user, or retry with the exact name
      └─ "no match" ─────────► list_services() → retry with the right name
User: "Any open high-urgency incidents? Acked?"
 └─ list_open_incidents(urgency="high") → counts.unacknowledged + per-incident acknowledged_by
User: "Dig into the first one"
 └─ get_incident_context(incident="<id>")
```

`scripts/demo.py` replays this sequence, including the recovery path, since the sample account has no "Payments" service.

## Design

```
src/pagerduty_mcp/
  server.py      MCP layer only: tool names, typed/annotated schemas, descriptions, error → ToolError mapping
  tools.py       Domain logic: service resolution, on-call grouping, incident queries, context assembly
  formatting.py  Pure functions: raw PagerDuty JSON → compact, LLM-friendly dicts (no I/O)
  client.py      Async HTTP client: auth, pagination, retry/rate-limit handling, typed errors
```

Each layer can be tested without the one above it. `tools.py` doesn't import the MCP SDK, so the same logic could back a CLI or a different agent framework.

### Decisions worth calling out

**Tool design (written for the model, not the API)**
- **Tools are task-shaped, not 1:1 endpoint wrappers.** Answering "who's on call for X" takes three or more API calls: resolve service → escalation policy → `/oncalls` → contact methods per user. Doing that inside one tool removes the chance of a multi-step model error and saves tokens.
- **Names, not IDs.** Users say "Payments", not `PSVC001`. Resolution order: exact ID → exact case-insensitive name → single substring match. If several services match, the tool returns an **error listing the candidates** instead of guessing, because answering for the wrong service is worse than asking.
- **Compact output.** PagerDuty objects are full of `self` / `type` / `html_url` reference noise. Tools return only the relevant fields, pre-compute things models get wrong (`open_for: "23d 14h"`, explicit `acknowledged: true/false`, `counts.unacknowledged`), and cap alert payloads at 1,500 characters each.
- **Actionable errors.** In MCP SDK v2, only `ToolError` messages reach the model; any other exception becomes an opaque "Error executing tool". Every anticipated failure is mapped to a message that says what to do next: retry with a different name, call `list_services`, don't retry a 401, or wait after a rate limit.
- **Incident context degrades gracefully.** Its seven API calls run concurrently. If a secondary section fails (alerts, notes, a plan-gated `past_incidents` / `related_incidents`), it is listed under `warnings` and the rest is still returned.

**PagerDuty API details**
- **`date_range=all` on open incidents.** Without it, `/incidents` only searches a recent window (roughly the last month), which would **silently hide long-running open incidents**, the ones that most need attention.
- **All escalation levels are returned, ordered.** Level 1 is labeled as paged first, so the model can tell the primary from backups. `/oncalls` is called with `earliest=true` and users are de-duplicated per level (one person can be on call through several schedules). `on_call_until: null` means the person is on call permanently (targeted directly by the policy, not through a schedule).
- **Contact methods keep `enabled: false`.** A disabled SMS number won't receive pages. Including this lets the model steer people to a channel that works.
- **Pagination and rate limits.** All list calls page through `offset` / `limit` / `more` (100 items per page). Each tool caps the total (for example, 500 open incidents) and reports truncation (`total_open: "500+"`) instead of silently cutting the list. 429 and 5xx responses are retried up to three times. The delay comes from `Retry-After`, then PagerDuty's `ratelimit-reset` header, then exponential backoff with jitter. Contact-method lookups run with at most five requests at a time, to stay well under the 960 requests/minute limit.
- **Timestamps.** PagerDuty mixes `Z` and `-08:00` offsets across endpoints (notes vs. log entries), so timelines are sorted on parsed datetimes, not strings.

### Assumptions

- **First and last name** are derived by splitting the user's single `name` field on the first space ("Mary Ann Smith" → `Mary` / `Ann Smith`). PagerDuty has no separate first/last name fields. The full name could be returned instead if a customer's naming conventions make this unreliable.
- **"On call for a service"** means on call for the service's escalation policy right now, at any level.
- **"Open"** means `triggered` or `acknowledged`.
- **One API token per server process** (stdio, single user). A hosted, multi-tenant deployment would use Streamable HTTP with per-user OAuth, so each user sees only what their PagerDuty permissions allow.

### Tradeoffs and what I'd do next

- **Per-user contact-method calls (N+1).** `/oncalls` only embeds contact-method *references*, so each on-call user costs one extra request (run concurrently, with a limit). That is fine for the handful of people on call per service. For account-wide on-call questions I'd add a short-lived cache of users and contact methods.
- **No caching.** Data is always fresh. That is the right default for incident response, but a 30–60 second TTL cache on services and escalation policies would cut latency and rate-limit usage for chatty agents.
- **Read-only by design.** Natural next tools are `acknowledge_incident` and `add_incident_note`. Those need confirmation UX (`destructiveHint`, human-in-the-loop) and a user-scoped `From` header, so I left them out of scope.
- **Alerts in the sample account are empty**, so alert formatting (Events API v2 `cef_details` vs. legacy `body.details`) is covered by mocked tests, not live data.
- **Other future work:** a `get_schedule(service, when)` tool ("who's on call this weekend?"), team-scoped filters, and outputs declared with Pydantic models so clients receive a typed `outputSchema`.

## Testing

- **`tests/test_client.py`**: auth headers, pagination and truncation, 429 retry honoring `Retry-After` / `ratelimit-reset`, giving up after the maximum retries, 5xx and transport retries, and 4xx not retried.
- **`tests/test_formatting.py`**: name splitting, contact-method grouping (country code, disabled flag, push notifications dropped), open vs. resolved durations, alert payload truncation, and sorting across mixed timezone offsets.
- **`tests/test_tools.py`**: service resolution (by ID, ID-lookalike fallback, exact vs. partial, ambiguous, unknown), on-call grouping and de-duplication, partial contact-lookup failure, coverage gaps, incident query parameters and counts, and incident-context assembly with partial or plan-gated failures.
- **`tests/test_server.py`**: end to end through the **MCP protocol** with an in-process client. Checks tool list, schemas and enums, read-only annotations, structured results, and that errors reach the model with useful text.
- **`tests/test_live.py`** (`-m live`): smoke tests against the real sample account.

The PagerDuty HTTP API is mocked with [respx](https://lundberg.github.io/respx/), and retry sleeps are injected, so the offline suite runs in about one second.

## How I used AI assistance

I used Claude Code as a pair programmer. Before designing anything, it probed the sample account with `curl`. That surfaced the `/incidents` default time window, the contact-method references on `/oncalls`, mixed timestamp offsets, plan-gated endpoints, and the skeleton's `mcp.py` filename, which shadows the `mcp` package. It then drafted the code and tests. I directed the tool design (task-shaped tools, name resolution, error semantics) and reviewed the output. Smoke runs against real data caught two bugs, which were fixed and covered by tests: resolved incidents reporting "open for 2151 days", and string-sorted timelines.
