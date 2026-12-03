from datetime import datetime, timezone

import httpx
import pytest

from pagerduty_mcp import tools
from pagerduty_mcp.tools import UserFacingError

from .conftest import contact_methods, incident, oncall, service

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 11, 28, 12, 30, tzinfo=timezone.utc)


# ----------------------------------------------------------- resolve_service


async def test_resolve_by_id(api, client):
    api.get("/services/PSVC001").respond(json={"service": service("PSVC001", "Payments")})
    assert (await tools.resolve_service(client, "PSVC001"))["name"] == "Payments"


async def test_resolve_id_lookalike_falls_back_to_name_search(api, client):
    api.get("/services/PAYMENTS").respond(404, json={"error": {"message": "Not Found"}})
    api.get("/services").respond(json={"services": [service("PSVC001", "PAYMENTS")]})
    assert (await tools.resolve_service(client, "PAYMENTS"))["id"] == "PSVC001"


async def test_resolve_prefers_exact_case_insensitive_name(api, client):
    api.get("/services", params={"query": "payments"}).respond(
        json={"services": [service("P1", "Payments"), service("P2", "Payments Gateway")]}
    )
    assert (await tools.resolve_service(client, "payments"))["id"] == "P1"


async def test_resolve_single_partial_match(api, client):
    api.get("/services").respond(json={"services": [service("P2", "Payments Gateway")]})
    assert (await tools.resolve_service(client, "gateway"))["id"] == "P2"


async def test_resolve_ambiguous_lists_candidates(api, client):
    api.get("/services").respond(json={"services": [service("P2", "Payments API"), service("P3", "Payments DB")]})
    with pytest.raises(UserFacingError, match=r"ambiguous.*'Payments API' \(P2\).*'Payments DB' \(P3\)"):
        await tools.resolve_service(client, "pay")


async def test_resolve_unknown_points_to_list_services(api, client):
    api.get("/services").respond(json={"services": []})
    with pytest.raises(UserFacingError, match="list_services"):
        await tools.resolve_service(client, "Nope")


async def test_resolve_requires_input(client):
    with pytest.raises(UserFacingError):
        await tools.resolve_service(client, "  ")


# ------------------------------------------------------------- who_is_on_call


def _mock_payments(api):
    api.get("/services").respond(json={"services": [service("PSVC001", "Payments", ep_id="PEP0001")]})


async def test_who_is_on_call_groups_levels_and_adds_contacts(api, client):
    _mock_payments(api)
    oncalls = api.get("/oncalls").respond(
        json={
            "oncalls": [
                oncall("PU2", "Grace Hopper", level=2),
                oncall("PU1", "Ada Lovelace", level=1, schedule="Primary", end="2026-11-29T09:00:00Z"),
                # same person at same level via a second schedule -> de-duplicated
                oncall("PU1", "Ada Lovelace", level=1, schedule="Weekend"),
            ],
            "more": False,
        }
    )
    api.get("/users/PU1/contact_methods").respond(json=contact_methods("ada@x.com"))
    api.get("/users/PU2/contact_methods").respond(json=contact_methods("grace@x.com", sms_enabled=False))

    out = await tools.who_is_on_call(client, "Payments")

    params = oncalls.calls.last.request.url.params
    assert params["escalation_policy_ids[]"] == "PEP0001"
    assert params["include[]"] == "users"
    assert params["earliest"] == "true"

    assert out["service"]["name"] == "Payments"
    assert [lvl["level"] for lvl in out["escalation_levels"]] == [1, 2]
    (ada,) = out["escalation_levels"][0]["people"]
    assert (ada["first_name"], ada["last_name"]) == ("Ada", "Lovelace")
    assert ada["via_schedules"] == ["Primary", "Weekend"]
    assert ada["on_call_until"] == "2026-11-29T09:00:00Z"
    assert ada["contact_methods"]["email"][0]["address"] == "ada@x.com"
    grace = out["escalation_levels"][1]["people"][0]
    assert grace["contact_methods"]["sms"][0]["enabled"] is False
    assert "Level 1" in out["note"]
    assert "warnings" not in out


async def test_who_is_on_call_tolerates_contact_lookup_failure(api, client):
    _mock_payments(api)
    api.get("/oncalls").respond(json={"oncalls": [oncall("PU1", "Ada Lovelace")]})
    api.get("/users/PU1/contact_methods").respond(403, json={"error": {"message": "Forbidden"}})

    out = await tools.who_is_on_call(client, "Payments")
    assert out["escalation_levels"][0]["people"][0]["contact_methods"] is None
    assert "PU1" in out["warnings"][0]


async def test_who_is_on_call_reports_coverage_gap(api, client):
    _mock_payments(api)
    api.get("/oncalls").respond(json={"oncalls": []})
    out = await tools.who_is_on_call(client, "Payments")
    assert out["escalation_levels"] == []
    assert "coverage gap" in out["note"]


# -------------------------------------------------------- list_open_incidents


async def test_open_incidents_query_params_and_counts(api, client):
    route = api.get("/incidents").respond(
        json={
            "incidents": [
                incident("Q1", status="triggered", urgency="high"),
                incident("Q2", status="acknowledged", urgency="high", acked_by="Grace Hopper"),
                incident("Q3", status="triggered", urgency="low"),
            ],
            "more": False,
        }
    )
    out = await tools.list_open_incidents(client, limit=2, now=NOW)

    params = route.calls.last.request.url.params
    assert params.get_list("statuses[]") == ["triggered", "acknowledged"]
    assert params["date_range"] == "all"  # don't silently drop incidents older than ~30 days
    assert "service_ids[]" not in params

    assert out["total_open"] == 3
    assert out["counts"] == {
        "by_status": {"triggered": 2, "acknowledged": 1},
        "by_urgency": {"high": 2, "low": 1},
        "unacknowledged": 2,
    }
    assert out["showing"] == 2
    assert [i["id"] for i in out["incidents"]] == ["Q1", "Q2"]
    assert out["incidents"][1]["acknowledged_by"][0]["by"] == "Grace Hopper"


async def test_open_incidents_filters_by_service_urgency_status(api, client):
    _mock_payments(api)
    route = api.get("/incidents").respond(json={"incidents": [], "more": False})
    out = await tools.list_open_incidents(client, service="Payments", urgency="high", status="triggered")
    params = route.calls.last.request.url.params
    assert params["service_ids[]"] == "PSVC001"
    assert params["urgencies[]"] == "high"
    assert params.get_list("statuses[]") == ["triggered"]
    assert out["filters"]["service"] == {"id": "PSVC001", "name": "Payments"}
    assert out["total_open"] == 0


async def test_open_incidents_reports_truncation(api, client, monkeypatch):
    monkeypatch.setattr(tools, "MAX_OPEN_INCIDENTS_SCAN", 2)
    api.get("/incidents").respond(json={"incidents": [incident("Q1"), incident("Q2")], "more": True})
    out = await tools.list_open_incidents(client)
    assert out["total_open"] == "2+"


@pytest.mark.parametrize("kwargs", [{"urgency": "critical"}, {"status": "resolved"}])
async def test_open_incidents_rejects_bad_filters(client, kwargs):
    with pytest.raises(UserFacingError):
        await tools.list_open_incidents(client, **kwargs)


# ------------------------------------------------------- get_incident_context


def _mock_incident_context(api, inc_ref="Q1INC"):
    api.get(f"/incidents/{inc_ref}").respond(json={"incident": incident("Q1INC", number=42)})
    api.get("/incidents/Q1INC/alerts").respond(
        json={
            "alerts": [
                {
                    "id": "A1",
                    "status": "triggered",
                    "severity": "critical",
                    "summary": "p99 latency 2.4s",
                    "created_at": "2026-11-28T09:59:00Z",
                    "body": {"cef_details": {"source_origin": "checkout-api", "details": {"p99_ms": 2400}}},
                }
            ],
            "more": False,
        }
    )
    api.get("/incidents/Q1INC/notes").respond(
        json={
            "notes": [  # API returns newest first, with mixed offsets
                {"created_at": "2026-11-28T02:20:00-08:00", "user": {"summary": "Grace"}, "content": "rolled back"},
                {"created_at": "2026-11-28T10:10:00Z", "user": {"summary": "Ada"}, "content": "looking"},
            ]
        }
    )
    api.get("/incidents/Q1INC/log_entries").respond(
        json={
            "log_entries": [
                {"type": "acknowledge_log_entry", "created_at": "2026-11-28T10:05:00Z",
                 "agent": {"summary": "Ada"}, "summary": "Acknowledged by Ada."},
                {"type": "trigger_log_entry", "created_at": "2026-11-28T10:00:00Z",
                 "agent": {"summary": "Datadog"}, "summary": "Triggered through the API."},
            ],
            "more": False,
        }
    )
    api.get("/services/PSVC001").respond(json={"service": service("PSVC001", "Payments")})
    api.get("/oncalls").respond(json={"oncalls": [oncall("PU1", "Ada Lovelace")]})
    api.get("/incidents/Q1INC/past_incidents").respond(
        json={"past_incidents": [{"incident": {"id": "QOLD", "title": "Checkout slow", "created_at": "2026-10-01T00:00:00Z"}, "score": 0.9}]}
    )
    api.get("/incidents/Q1INC/related_incidents").respond(402, json={"error": {"message": "Payment Required"}})


async def test_incident_context_assembles_everything(api, client):
    _mock_incident_context(api, inc_ref="42")
    out = await tools.get_incident_context(client, "#42", now=NOW)

    assert out["incident"]["id"] == "Q1INC"
    assert out["incident"]["description"] is None  # identical to title -> omitted as noise
    assert out["service"]["description"] == "Payments service"
    assert out["current_on_call"] == [{"level": 1, "people": ["Ada Lovelace"]}]
    alert = out["alerts"]["most_recent"][0]
    assert alert["source"] == "checkout-api" and alert["details"] == {"p99_ms": 2400}
    assert [e["event"] for e in out["timeline"]] == ["trigger", "acknowledge"]
    assert [n["content"] for n in out["notes"]] == ["looking", "rolled back"]
    assert out["similar_past_incidents"] == [
        {"id": "QOLD", "title": "Checkout slow", "created_at": "2026-10-01T00:00:00Z", "similarity_score": 0.9}
    ]
    # plan-gated endpoint degrades to a warning instead of failing the call
    assert out["related_incidents"] == []
    assert out["warnings"] == ["related incidents: not available for this account/token"]


async def test_incident_context_accepts_url(api, client):
    _mock_incident_context(api)
    out = await tools.get_incident_context(client, "https://acme.pagerduty.com/incidents/Q1INC/timeline")
    assert out["incident"]["number"] == 42


async def test_incident_context_partial_failure_is_a_warning(api, client):
    _mock_incident_context(api)
    api.get("/incidents/Q1INC/alerts").mock(side_effect=httpx.Response(400, json={"error": {"message": "bad"}}))
    out = await tools.get_incident_context(client, "Q1INC")
    assert out["alerts"]["most_recent"] == []
    assert any(w.startswith("alerts: failed to load") for w in out["warnings"])
    assert out["timeline"]  # rest still present


async def test_incident_context_unknown_incident(api, client):
    api.get("/incidents/NOPE123").respond(404, json={"error": {"message": "Incident Not Found"}})
    with pytest.raises(UserFacingError, match="list_open_incidents"):
        await tools.get_incident_context(client, "NOPE123")
