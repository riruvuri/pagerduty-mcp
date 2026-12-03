"""Domain logic behind each MCP tool. Independent of the MCP SDK so it can be
unit-tested (and reused from a CLI/agent) with just a PagerDutyClient.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable
from datetime import datetime, timezone
from typing import Any, TypeVar

from .client import AuthError, NotFoundError, PagerDutyClient, PagerDutyError
from .formatting import (
    format_alert,
    format_contact_methods,
    format_incident_summary,
    format_log_entry,
    format_note,
    format_service,
    ref_name,
    sort_key,
    split_name,
)

T = TypeVar("T")

OPEN_STATUSES = ("triggered", "acknowledged")
# PagerDuty object IDs are uppercase alphanumerics: 7 chars (PXXXXXX) or 14 (Q...).
_ID_RE = re.compile(r"^[A-Z0-9]{7,20}$")
_INCIDENT_URL_RE = re.compile(r"/incidents/([A-Za-z0-9]+)")
CONTACT_FETCH_CONCURRENCY = 5  # stay polite w.r.t. the 960 req/min rate limit
MAX_OPEN_INCIDENTS_SCAN = 500


class UserFacingError(Exception):
    """An anticipated problem with the request (unknown/ambiguous service, bad
    input). The message is written for the model: it says what went wrong and
    what to do next."""


# --------------------------------------------------------------- services


def _service_brief(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": s["id"],
        "name": s.get("name") or s.get("summary"),
        "status": s.get("status"),
        "escalation_policy": ref_name(s.get("escalation_policy")),
    }


async def list_services(client: PagerDutyClient, query: str = "") -> dict[str, Any]:
    params = {"query": query} if query else {}
    services, truncated = await client.paginate("/services", "services", params)
    return {
        "services": [_service_brief(s) for s in services],
        "count": len(services),
        "truncated": truncated,
    }


async def resolve_service(client: PagerDutyClient, ref: str) -> dict[str, Any]:
    """Resolve a service by ID or (partial, case-insensitive) name.

    Order: exact ID -> exact name -> single substring match. Multiple fuzzy
    matches raise a UserFacingError listing the candidates, so the model asks
    the user (or picks) instead of silently answering for the wrong service.
    """
    ref = (ref or "").strip()
    if not ref:
        raise UserFacingError("A service name or ID is required.")

    if _ID_RE.match(ref):
        try:
            return (await client.get(f"/services/{ref}"))["service"]
        except NotFoundError:
            pass  # might be a name that happens to look like an ID

    matches, _ = await client.paginate("/services", "services", {"query": ref})
    exact = [s for s in matches if s["name"].casefold() == ref.casefold()]
    if len(exact) == 1:
        return exact[0]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise UserFacingError(
            f"No PagerDuty service matches '{ref}'. Call list_services (optionally with a "
            "shorter query) to see available service names, then retry with an exact name or ID."
        )
    candidates = ", ".join(f"'{s['name']}' ({s['id']})" for s in (exact or matches)[:15])
    raise UserFacingError(
        f"'{ref}' is ambiguous; it matches {len(exact or matches)} services: {candidates}. "
        "Retry with the exact service name or ID (ask the user if unclear)."
    )


# ---------------------------------------------------------------- on-call


async def _current_oncalls(client: PagerDutyClient, escalation_policy_id: str) -> list[dict[str, Any]]:
    oncalls, _ = await client.paginate(
        "/oncalls",
        "oncalls",
        {
            "escalation_policy_ids[]": escalation_policy_id,
            "include[]": "users",
            # one row per (policy, level, user): drops duplicate future shifts
            "earliest": "true",
        },
    )
    return oncalls


def _group_by_level(oncalls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group on-call rows by escalation level, de-duplicating users per level
    (a user can be on call at one level via several schedules)."""
    levels: dict[int, dict[str, dict[str, Any]]] = {}
    for oc in oncalls:
        user = oc.get("user") or {}
        uid = user.get("id")
        if not uid:
            continue
        level = levels.setdefault(oc.get("escalation_level", 0), {})
        person = level.get(uid)
        if person is None:
            first, last = split_name(user.get("name") or user.get("summary"))
            person = level[uid] = {
                "user_id": uid,
                "first_name": first,
                "last_name": last,
                "time_zone": user.get("time_zone"),
                "via_schedules": [],
                # null end == permanently on call (user is targeted directly by the policy)
                "on_call_until": oc.get("end"),
            }
        if oc.get("schedule"):
            person["via_schedules"].append(ref_name(oc["schedule"]))
    return [{"level": lvl, "people": list(people.values())} for lvl, people in sorted(levels.items())]


async def _gather_limited(coros: list[Awaitable[T]], limit: int) -> list[T | BaseException]:
    sem = asyncio.Semaphore(limit)

    async def run(c: Awaitable[T]) -> T:
        async with sem:
            return await c

    return await asyncio.gather(*(run(c) for c in coros), return_exceptions=True)


async def who_is_on_call(client: PagerDutyClient, service: str) -> dict[str, Any]:
    svc = await resolve_service(client, service)
    ep = svc.get("escalation_policy") or {}
    levels = _group_by_level(await _current_oncalls(client, ep["id"]))

    user_ids = sorted({p["user_id"] for lvl in levels for p in lvl["people"]})
    results = await _gather_limited(
        [client.get(f"/users/{uid}/contact_methods") for uid in user_ids], CONTACT_FETCH_CONCURRENCY
    )
    contacts: dict[str, Any] = {}
    warnings: list[str] = []
    for uid, res in zip(user_ids, results):
        if isinstance(res, BaseException):
            if not isinstance(res, PagerDutyError):
                raise res
            warnings.append(f"Could not load contact methods for user {uid}: {res}")
            contacts[uid] = None
        else:
            contacts[uid] = format_contact_methods(res.get("contact_methods", []))
    for lvl in levels:
        for p in lvl["people"]:
            p["contact_methods"] = contacts.get(p["user_id"])

    out: dict[str, Any] = {
        "service": {"id": svc["id"], "name": svc.get("name"), "status": svc.get("status")},
        "escalation_policy": {"id": ep.get("id"), "name": ref_name(ep)},
        "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "escalation_levels": levels,
    }
    if levels:
        out["note"] = (
            f"Level {levels[0]['level']} responders are paged first; higher levels are escalation backups."
        )
    else:
        out["note"] = "Nobody is currently on call for this service's escalation policy (coverage gap)."
    if warnings:
        out["warnings"] = warnings
    return out


# -------------------------------------------------------------- incidents


async def list_open_incidents(
    client: PagerDutyClient,
    service: str | None = None,
    urgency: str | None = None,
    status: str | None = None,
    limit: int = 25,
    now: datetime | None = None,
) -> dict[str, Any]:
    if urgency not in (None, "high", "low"):
        raise UserFacingError("urgency must be 'high' or 'low'.")
    if status not in (None, *OPEN_STATUSES):
        raise UserFacingError("status must be 'triggered' or 'acknowledged'.")
    limit = max(1, min(limit, 100))

    params: dict[str, Any] = {
        "statuses[]": [status] if status else list(OPEN_STATUSES),
        # Without this the API only searches roughly the last month, silently
        # hiding long-running open incidents.
        "date_range": "all",
        "sort_by": "created_at:desc",
    }
    if urgency:
        params["urgencies[]"] = urgency
    svc = None
    if service:
        svc = await resolve_service(client, service)
        params["service_ids[]"] = svc["id"]

    incidents, truncated = await client.paginate(
        "/incidents", "incidents", params, max_items=MAX_OPEN_INCIDENTS_SCAN
    )
    summaries = [format_incident_summary(i, now) for i in incidents]

    by_status = {s: sum(1 for i in summaries if i["status"] == s) for s in OPEN_STATUSES}
    by_urgency = {u: sum(1 for i in summaries if i["urgency"] == u) for u in ("high", "low")}
    return {
        "filters": {
            "service": {"id": svc["id"], "name": svc["name"]} if svc else None,
            "urgency": urgency,
            "status": status or "triggered+acknowledged",
        },
        "total_open": f"{len(summaries)}+" if truncated else len(summaries),
        "counts": {
            "by_status": by_status,
            "by_urgency": by_urgency,
            "unacknowledged": sum(1 for i in summaries if not i["acknowledged"]),
        },
        "showing": min(limit, len(summaries)),
        "incidents": summaries[:limit],
    }


def _incident_ref(ref: str) -> str:
    """Accept an incident ID, number ('6', '#6') or a PagerDuty incident URL."""
    ref = (ref or "").strip()
    if not ref:
        raise UserFacingError("An incident ID, number, or URL is required.")
    m = _INCIDENT_URL_RE.search(ref)
    if m:
        return m.group(1)
    return ref.lstrip("#")


async def _best_effort(aw: Awaitable[T], label: str, warnings: list[str], default: T) -> T:
    """Secondary context must never sink the whole answer: record and move on."""
    try:
        return await aw
    except PagerDutyError as exc:
        if isinstance(exc, (AuthError, NotFoundError)) or exc.status_code == 402:
            # e.g. past/related incidents are plan-gated, or absent for old incidents
            warnings.append(f"{label}: not available for this account/token")
        else:
            warnings.append(f"{label}: failed to load ({exc})")
    return default


def _format_neighbor(item: dict[str, Any]) -> dict[str, Any]:
    inc = item.get("incident") or item
    out = {
        "id": inc.get("id"),
        "title": inc.get("title") or inc.get("summary"),
        "created_at": inc.get("created_at"),
    }
    if "score" in item:
        out["similarity_score"] = item["score"]
    if item.get("relationships"):
        out["relationship"] = [r.get("type") for r in item["relationships"]]
    return out


async def get_incident_context(
    client: PagerDutyClient,
    incident: str,
    max_alerts: int = 10,
    now: datetime | None = None,
) -> dict[str, Any]:
    ref = _incident_ref(incident)
    try:
        inc = (await client.get(f"/incidents/{ref}"))["incident"]
    except NotFoundError:
        raise UserFacingError(
            f"No incident found for '{incident}'. Pass an incident ID (e.g. Q1V5DUDCJXCNJT), "
            "incident number, or URL; use list_open_incidents to find one."
        ) from None
    iid = inc["id"]
    warnings: list[str] = []
    ep_id = (inc.get("escalation_policy") or {}).get("id")
    service_id = (inc.get("service") or {}).get("id")

    async def no_value() -> None:
        return None

    alerts, notes, log, service, oncalls, past, related = await asyncio.gather(
        _best_effort(
            client.paginate(
                f"/incidents/{iid}/alerts", "alerts", {"sort_by": "created_at:desc"}, max_items=max_alerts
            ),
            "alerts", warnings, ([], False),
        ),
        _best_effort(client.get(f"/incidents/{iid}/notes"), "notes", warnings, {}),
        _best_effort(
            client.paginate(f"/incidents/{iid}/log_entries", "log_entries", {"is_overview": "true"}, max_items=50),
            "timeline", warnings, ([], False),
        ),
        _best_effort(client.get(f"/services/{service_id}"), "service", warnings, {})
        if service_id else no_value(),
        _best_effort(_current_oncalls(client, ep_id), "current on-call", warnings, [])
        if ep_id else no_value(),
        _best_effort(client.get(f"/incidents/{iid}/past_incidents", {"limit": 5}), "past incidents", warnings, {}),
        _best_effort(client.get(f"/incidents/{iid}/related_incidents"), "related incidents", warnings, {}),
    )

    summary = format_incident_summary(inc, now)
    summary.update(
        {
            "description": inc.get("description") if inc.get("description") != inc.get("title") else None,
            "incident_key": inc.get("incident_key"),
            "last_status_change_at": inc.get("last_status_change_at"),
            "resolved_at": inc.get("resolved_at"),
            "teams": [ref_name(t) for t in inc.get("teams") or []],
        }
    )
    if inc.get("conference_bridge"):
        summary["conference_bridge"] = inc["conference_bridge"]

    alert_list, alerts_truncated = alerts
    timeline = [format_log_entry(e) for e in log[0]]
    timeline.sort(key=lambda e: sort_key(e["at"]))  # API returns newest first; oldest-first reads as a story
    note_list = sorted((format_note(n) for n in (notes or {}).get("notes", [])), key=lambda n: sort_key(n["at"]))

    oncall_levels = [
        {"level": lvl["level"], "people": [f"{p['first_name']} {p['last_name']}".strip() for p in lvl["people"]]}
        for lvl in _group_by_level(oncalls or [])
    ]

    out: dict[str, Any] = {
        "incident": summary,
        "service": format_service((service or {}).get("service") or inc.get("service") or {}),
        "current_on_call": oncall_levels,
        "alerts": {
            "counts": inc.get("alert_counts"),
            "most_recent": [format_alert(a) for a in alert_list],
            "truncated": alerts_truncated,
        },
        "notes": note_list,
        "timeline": timeline,
        "similar_past_incidents": [_format_neighbor(p) for p in (past or {}).get("past_incidents", [])],
        "related_incidents": [_format_neighbor(r) for r in (related or {}).get("related_incidents", [])],
    }
    if warnings:
        out["warnings"] = warnings
    return out
