import httpx
import pytest

from pagerduty_mcp.client import AuthError, NotFoundError, PagerDutyError, RateLimitError

pytestmark = pytest.mark.anyio


async def test_sends_auth_and_version_headers(api, client):
    route = api.get("/services").respond(json={"services": []})
    await client.get("/services")
    req = route.calls.last.request
    assert req.headers["Authorization"] == "Token token=test-token"
    assert req.headers["Accept"] == "application/vnd.pagerduty+json;version=2"


async def test_paginate_follows_more_flag(api, client):
    route = api.get("/services").mock(
        side_effect=[
            httpx.Response(200, json={"services": [{"id": "A"}, {"id": "B"}], "more": True}),
            httpx.Response(200, json={"services": [{"id": "C"}], "more": False}),
        ]
    )
    items, truncated = await client.paginate("/services", "services")
    assert [i["id"] for i in items] == ["A", "B", "C"]
    assert truncated is False
    offsets = [c.request.url.params["offset"] for c in route.calls]
    assert offsets == ["0", "2"]


async def test_paginate_stops_at_max_items_and_reports_truncation(api, client):
    api.get("/incidents").respond(json={"incidents": [{"id": "1"}, {"id": "2"}], "more": True})
    items, truncated = await client.paginate("/incidents", "incidents", max_items=2)
    assert len(items) == 2
    assert truncated is True


async def test_retries_429_honoring_retry_after(api, client, sleeps):
    api.get("/services").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"message": "Rate Limit"}}),
            httpx.Response(200, json={"services": []}),
        ]
    )
    assert await client.get("/services") == {"services": []}
    assert sleeps == [7.0]


async def test_uses_ratelimit_reset_header_when_no_retry_after(api, client, sleeps):
    api.get("/services").mock(
        side_effect=[
            httpx.Response(429, headers={"ratelimit-reset": "3"}),
            httpx.Response(200, json={}),
        ]
    )
    await client.get("/services")
    assert sleeps == [3.0]


async def test_gives_up_after_max_retries_on_429(api, client, sleeps):
    api.get("/services").respond(429, json={"error": {"message": "Rate Limit Exceeded"}})
    with pytest.raises(RateLimitError):
        await client.get("/services")
    assert len(sleeps) == 3


async def test_retries_5xx_and_transport_errors(api, client):
    api.get("/services").mock(
        side_effect=[
            httpx.ConnectError("boom"),
            httpx.Response(503),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    assert await client.get("/services") == {"ok": True}


@pytest.mark.parametrize(
    ("status", "exc"), [(401, AuthError), (403, AuthError), (404, NotFoundError), (400, PagerDutyError)]
)
async def test_client_errors_are_not_retried(api, client, sleeps, status, exc):
    route = api.get("/thing").respond(status, json={"error": {"message": "nope", "errors": ["detail"]}})
    with pytest.raises(exc) as info:
        await client.get("/thing")
    assert route.call_count == 1
    assert sleeps == []
    assert "nope (detail)" in str(info.value)
