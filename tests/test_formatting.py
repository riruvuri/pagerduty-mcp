from datetime import datetime, timezone

import pytest

from pagerduty_mcp.formatting import (
    MAX_DETAIL_CHARS,
    format_alert,
    format_contact_methods,
    format_incident_summary,
    humanize_duration,
    sort_key,
    split_name,
)

from .conftest import contact_methods, incident

NOW = datetime(2026, 11, 28, 12, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Kyle Martinez", ("Kyle", "Martinez")),
        ("Mary Ann Smith", ("Mary", "Ann Smith")),
        ("Cher", ("Cher", "")),
        ("  ", ("", "")),
        (None, ("", "")),
    ],
)
def test_split_name(name, expected):
    assert split_name(name) == expected


def test_contact_methods_grouped_with_country_code_and_disabled_flag():
    out = format_contact_methods(contact_methods("a@x.com", sms_enabled=False)["contact_methods"])
    assert out["email"] == [{"label": "Work", "address": "a@x.com"}]
    assert out["phone"] == [{"label": "Mobile", "address": "+1 5555550100"}]
    assert out["sms"] == [{"label": "Mobile", "address": "+1 5555550100", "enabled": False}]
    assert set(out) == {"email", "phone", "sms"}  # push notifications dropped


def test_contact_methods_empty_lists_when_none():
    assert format_contact_methods([]) == {"email": [], "phone": [], "sms": []}


def test_humanize_duration():
    assert humanize_duration("2026-11-28T12:25:00Z", NOW) == "5m"
    assert humanize_duration("2026-11-28T10:00:00Z", NOW) == "2h 30m"
    assert humanize_duration("2026-11-25T10:00:00Z", NOW) == "3d 2h"
    assert humanize_duration(None, NOW) is None


def test_incident_summary_unacknowledged():
    s = format_incident_summary(incident(), NOW)
    assert s["acknowledged"] is False
    assert s["acknowledged_by"] == []
    assert s["assigned_to"] == ["Ada Lovelace"]
    assert s["priority"] == "P1"
    assert s["service"] == {"id": "PSVC001", "name": "Payments"}
    assert s["open_for"] == "2h 30m"
    assert "time_to_resolve" not in s


def test_incident_summary_acknowledged_by():
    s = format_incident_summary(incident(status="acknowledged", acked_by="Grace Hopper"), NOW)
    assert s["acknowledged"] is True
    assert s["acknowledged_by"] == [{"by": "Grace Hopper", "at": "2026-11-28T10:05:00Z"}]


def test_resolved_incident_reports_time_to_resolve_not_open_for():
    s = format_incident_summary(
        incident(status="resolved", created_at="2026-11-28T10:00:00Z", resolved_at="2026-11-28T10:45:00Z"), NOW
    )
    assert s["time_to_resolve"] == "45m"
    assert "open_for" not in s


def test_alert_details_from_events_v2_payload_and_truncation():
    alert = {
        "id": "A1",
        "status": "triggered",
        "severity": "critical",
        "summary": "CPU high",
        "body": {"cef_details": {"source_origin": "web-01", "details": {"cpu": 99}}},
    }
    out = format_alert(alert)
    assert out["source"] == "web-01"
    assert out["details"] == {"cpu": 99}

    alert["body"] = {"details": {"blob": "x" * 5000}}
    out = format_alert(alert)
    assert isinstance(out["details"], str)
    assert out["details"].endswith("chars total]")
    assert len(out["details"]) < MAX_DETAIL_CHARS + 50


def test_sort_key_handles_mixed_offsets():
    # 11:36-08:00 == 19:36Z, so it is AFTER 19:33Z even though it sorts first as a string
    stamps = ["2021-01-07T11:36:02-08:00", "2021-01-07T19:33:20Z"]
    assert sorted(stamps, key=sort_key) == ["2021-01-07T19:33:20Z", "2021-01-07T11:36:02-08:00"]
