"""Smoke tests against the real PagerDuty API (the sample account from the
assignment). Excluded by default; run with:

    uv run pytest -m live     (token from .env or PAGERDUTY_API_TOKEN)
"""

import os

import pytest

from pagerduty_mcp import tools
from pagerduty_mcp.client import PagerDutyClient
from pagerduty_mcp.server import load_env

load_env()

pytestmark = [
    pytest.mark.live,
    pytest.mark.anyio,
    pytest.mark.skipif(not os.environ.get("PAGERDUTY_API_TOKEN"), reason="PAGERDUTY_API_TOKEN not set"),
]


@pytest.fixture
async def live():
    async with PagerDutyClient(os.environ["PAGERDUTY_API_TOKEN"]) as c:
        yield c


async def test_live_list_services(live):
    out = await tools.list_services(live)
    assert out["count"] > 0


async def test_live_on_call_for_first_service(live):
    svc = (await tools.list_services(live))["services"][0]
    out = await tools.who_is_on_call(live, svc["id"])
    assert out["service"]["id"] == svc["id"]
    for lvl in out["escalation_levels"]:
        for p in lvl["people"]:
            assert p["first_name"]
            assert p["contact_methods"] is not None


async def test_live_open_incidents_and_context(live):
    out = await tools.list_open_incidents(live)
    assert isinstance(out["incidents"], list)
    if out["incidents"]:
        ctx = await tools.get_incident_context(live, out["incidents"][0]["id"])
        assert ctx["incident"]["id"] == out["incidents"][0]["id"]
        assert ctx["timeline"]
