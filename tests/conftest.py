from __future__ import annotations

from typing import Any

import pytest
import respx

from pagerduty_mcp.client import PagerDutyClient

BASE = "https://api.pagerduty.com"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def api():
    """respx router standing in for api.pagerduty.com. Unmatched calls fail the test."""
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        yield router


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
async def client(api, sleeps):
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    c = PagerDutyClient("test-token", sleep=fake_sleep)
    yield c
    await c.aclose()


# ---------------------------------------------------------------- builders


def ref(id_: str, summary: str, type_: str = "reference") -> dict[str, Any]:
    return {"id": id_, "type": type_, "summary": summary}


def service(id_: str, name: str, ep_id: str = "PEP0001") -> dict[str, Any]:
    return {
        "id": id_,
        "name": name,
        "status": "active",
        "description": f"{name} service",
        "escalation_policy": ref(ep_id, f"{name} Escalation", "escalation_policy_reference"),
        "teams": [ref("PTEAM01", "Platform", "team_reference")],
        "html_url": f"https://acme.pagerduty.com/service-directory/{id_}",
    }


def oncall(user_id: str, name: str, level: int = 1, schedule: str | None = None, end: str | None = None):
    return {
        "escalation_policy": ref("PEP0001", "Escalation", "escalation_policy_reference"),
        "escalation_level": level,
        "schedule": ref("PSCHED" + str(level), schedule, "schedule_reference") if schedule else None,
        "user": {"id": user_id, "name": name, "summary": name, "time_zone": "America/New_York"},
        "start": None,
        "end": end,
    }


def contact_methods(email: str, phone: str = "5555550100", sms_enabled: bool = True):
    return {
        "contact_methods": [
            {"type": "email_contact_method", "label": "Work", "address": email, "enabled": True},
            {"type": "phone_contact_method", "label": "Mobile", "address": phone, "country_code": 1, "enabled": True},
            {"type": "sms_contact_method", "label": "Mobile", "address": phone, "country_code": 1, "enabled": sms_enabled},
            {"type": "push_notification_contact_method", "label": "iPhone", "address": "device-token"},
        ]
    }


def incident(
    id_: str = "Q1INC",
    number: int = 42,
    status: str = "triggered",
    urgency: str = "high",
    acked_by: str | None = None,
    service_id: str = "PSVC001",
    service_name: str = "Payments",
    created_at: str = "2026-11-28T10:00:00Z",
    resolved_at: str | None = None,
) -> dict[str, Any]:
    return {
        "id": id_,
        "incident_number": number,
        "title": "Checkout latency > 2s",
        "description": "Checkout latency > 2s",
        "status": status,
        "urgency": urgency,
        "priority": ref("PPRI1", "P1", "priority"),
        "created_at": created_at,
        "resolved_at": resolved_at,
        "last_status_change_at": created_at,
        "incident_key": "abc123",
        "service": ref(service_id, service_name, "service_reference"),
        "escalation_policy": ref("PEP0001", "Payments Escalation", "escalation_policy_reference"),
        "teams": [ref("PTEAM01", "Platform", "team_reference")],
        "assignments": [{"at": created_at, "assignee": ref("PUSER01", "Ada Lovelace", "user_reference")}],
        "acknowledgements": (
            [{"at": "2026-11-28T10:05:00Z", "acknowledger": ref("PUSER01", acked_by, "user_reference")}]
            if acked_by
            else []
        ),
        "alert_counts": {"all": 1, "triggered": 1, "resolved": 0},
        "html_url": f"https://acme.pagerduty.com/incidents/{id_}",
    }
