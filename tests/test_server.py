"""End-to-end through the MCP protocol (in-process client <-> server), with the
PagerDuty API mocked. Verifies what a model actually sees: tool names, schemas,
annotations, structured results and error messages."""

import json

import pytest
from mcp import Client

from pagerduty_mcp.client import PagerDutyClient
from pagerduty_mcp.server import create_server

from .conftest import contact_methods, incident, oncall, service

pytestmark = pytest.mark.anyio


@pytest.fixture
def server(client: PagerDutyClient):
    return create_server(lambda: client)


async def test_lists_expected_read_only_tools(server):
    async with Client(server) as c:
        listed = {t.name: t for t in (await c.list_tools()).tools}
    assert set(listed) == {"list_services", "who_is_on_call", "list_open_incidents", "get_incident_context"}
    for t in listed.values():
        assert t.annotations.read_only_hint is True
        assert t.description
    urgency = listed["list_open_incidents"].input_schema["properties"]["urgency"]
    assert {"enum": ["high", "low"], "type": "string"} in urgency["anyOf"]
    assert listed["who_is_on_call"].input_schema["required"] == ["service"]


async def test_who_is_on_call_over_mcp(api, server):
    api.get("/services").respond(json={"services": [service("PSVC001", "Payments")]})
    api.get("/oncalls").respond(json={"oncalls": [oncall("PU1", "Ada Lovelace")]})
    api.get("/users/PU1/contact_methods").respond(json=contact_methods("ada@x.com"))
    async with Client(server) as c:
        r = await c.call_tool("who_is_on_call", {"service": "Payments"})
    assert not r.is_error
    person = json.loads(r.content[0].text)["escalation_levels"][0]["people"][0]
    assert person["first_name"] == "Ada"
    assert person["contact_methods"]["phone"][0]["address"] == "+1 5555550100"


async def test_open_incidents_over_mcp(api, server):
    api.get("/incidents").respond(json={"incidents": [incident(acked_by="Ada")], "more": False})
    async with Client(server) as c:
        r = await c.call_tool("list_open_incidents", {"urgency": "high"})
    assert not r.is_error
    assert json.loads(r.content[0].text)["incidents"][0]["acknowledged"] is True


async def test_user_facing_error_reaches_model(api, server):
    api.get("/services").respond(json={"services": []})
    async with Client(server) as c:
        r = await c.call_tool("who_is_on_call", {"service": "Payments"})
    assert r.is_error
    assert "No PagerDuty service matches 'Payments'" in r.content[0].text


async def test_auth_error_tells_model_not_to_retry(api, server):
    api.get("/incidents").respond(401, json={"error": {"message": "Unauthorized"}})
    async with Client(server) as c:
        r = await c.call_tool("list_open_incidents", {})
    assert r.is_error
    assert "do not retry" in r.content[0].text


async def test_schema_validation_rejects_bad_enum(server):
    async with Client(server) as c:
        r = await c.call_tool("list_open_incidents", {"urgency": "critical"})
    assert r.is_error


async def test_missing_token_is_reported(monkeypatch):
    monkeypatch.delenv("PAGERDUTY_API_TOKEN", raising=False)
    async with Client(create_server()) as c:
        r = await c.call_tool("list_services", {})
    assert r.is_error
    assert "PAGERDUTY_API_TOKEN" in r.content[0].text
