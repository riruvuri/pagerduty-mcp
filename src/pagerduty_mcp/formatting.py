"""Pure functions that turn raw PagerDuty JSON into compact, LLM-friendly dicts.

Design rule: tool output should be small, flat-ish, and self-explanatory. Raw
PagerDuty objects are full of `self`/`type`/reference noise that burns context
and confuses models, so we keep only the fields an on-call question needs.
Nothing here does I/O, which keeps it trivially unit-testable.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

CONTACT_TYPES = {
    "email_contact_method": "email",
    "phone_contact_method": "phone",
    "sms_contact_method": "sms",
}

MAX_DETAIL_CHARS = 1500  # cap per-alert payload so one noisy alert can't flood context


def split_name(full_name: str | None) -> tuple[str, str]:
    """PagerDuty users have a single `name` field; split on the first space.

    'Kyle Martinez' -> ('Kyle', 'Martinez'); 'Mary Ann Smith' -> ('Mary', 'Ann Smith');
    'Cher' -> ('Cher', ''). This is a heuristic (see README assumptions).
    """
    parts = (full_name or "").strip().split(maxsplit=1)
    if not parts:
        return "", ""
    return parts[0], parts[1] if len(parts) > 1 else ""


def format_contact_methods(methods: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group a user's contact methods into email / phone / sms lists.

    Push-notification and other types are dropped (not reachable by a human
    reading the answer). `enabled` is kept because a disabled SMS number is a
    real gotcha when someone tries to text the on-call engineer.
    """
    grouped: dict[str, list[dict[str, Any]]] = {"email": [], "phone": [], "sms": []}
    for m in methods:
        kind = CONTACT_TYPES.get(m.get("type", ""))
        if not kind:
            continue
        address = m.get("address", "")
        if kind in ("phone", "sms") and m.get("country_code"):
            address = f"+{m['country_code']} {address}"
        entry: dict[str, Any] = {"label": m.get("label") or m.get("summary"), "address": address}
        if m.get("enabled") is False:
            entry["enabled"] = False
        grouped[kind].append(entry)
    return grouped


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def sort_key(ts: str | None) -> datetime:
    """Chronological sort key. PagerDuty mixes offsets ('Z' vs '-08:00') across
    endpoints, so string comparison would misorder events."""
    return parse_ts(ts) or datetime.min.replace(tzinfo=timezone.utc)


def humanize_duration(start: str | None, end: datetime | None = None) -> str | None:
    """'2026-11-05T17:11:06Z' -> '23d 6h'. Models are unreliable at date math, so do it for them."""
    started = parse_ts(start)
    if started is None:
        return None
    end = end or datetime.now(timezone.utc)
    secs = max(0, int((end - started).total_seconds()))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def ref_name(ref: dict[str, Any] | None) -> str | None:
    """Name of a PagerDuty reference object (`{id, type, summary, ...}`)."""
    if not ref:
        return None
    return ref.get("summary") or ref.get("name") or ref.get("id")


def format_incident_summary(inc: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    acks = [
        {"by": ref_name(a.get("acknowledger")), "at": a.get("at")}
        for a in inc.get("acknowledgements") or []
    ]
    out: dict[str, Any] = {
        "id": inc["id"],
        "number": inc.get("incident_number"),
        "title": inc.get("title"),
        "status": inc.get("status"),
        "urgency": inc.get("urgency"),
        "priority": ref_name(inc.get("priority")),
        "service": {"id": (inc.get("service") or {}).get("id"), "name": ref_name(inc.get("service"))},
        "created_at": inc.get("created_at"),
        # Explicit boolean so "has anyone acknowledged it?" needs no inference.
        "acknowledged": bool(acks) or inc.get("status") == "acknowledged",
        "acknowledged_by": acks,
        "assigned_to": [ref_name(a.get("assignee")) for a in inc.get("assignments") or []],
        "escalation_policy": ref_name(inc.get("escalation_policy")),
        "url": inc.get("html_url"),
    }
    resolved_at = parse_ts(inc.get("resolved_at"))
    if resolved_at:
        out["time_to_resolve"] = humanize_duration(inc.get("created_at"), resolved_at)
    else:
        out["open_for"] = humanize_duration(inc.get("created_at"), now)
    return out


def _truncate_json(value: Any, limit: int = MAX_DETAIL_CHARS) -> Any:
    if value in (None, {}, []):
        return None
    text = json.dumps(value, default=str)
    if len(text) <= limit:
        return value
    return text[:limit] + f"... [truncated, {len(text)} chars total]"


def format_alert(alert: dict[str, Any]) -> dict[str, Any]:
    body = alert.get("body") or {}
    cef = body.get("cef_details") or {}
    return {
        "id": alert.get("id"),
        "status": alert.get("status"),
        "severity": alert.get("severity"),
        "summary": alert.get("summary"),
        "created_at": alert.get("created_at"),
        "source": cef.get("source_origin") or cef.get("source_component"),
        "integration": ref_name(alert.get("integration")),
        # Events API v2 payloads land in cef_details.details; email/v1 in body.details.
        "details": _truncate_json(body.get("details") or cef.get("details")),
    }


def format_note(note: dict[str, Any]) -> dict[str, Any]:
    return {"at": note.get("created_at"), "by": ref_name(note.get("user")), "content": note.get("content")}


def format_log_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "at": entry.get("created_at"),
        "event": (entry.get("type") or "").removesuffix("_log_entry"),
        "by": ref_name(entry.get("agent")),
        "summary": entry.get("summary"),
    }


def format_service(svc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": svc.get("id"),
        "name": svc.get("name") or svc.get("summary"),
        "status": svc.get("status"),
        "description": svc.get("description"),
        "escalation_policy": ref_name(svc.get("escalation_policy")),
        "teams": [ref_name(t) for t in svc.get("teams") or []],
        "url": svc.get("html_url"),
    }
