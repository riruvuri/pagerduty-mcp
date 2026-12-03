"""Thin async client for the PagerDuty REST API v2.

Responsibilities kept here (and only here):
  * auth + versioned Accept header
  * classic offset/limit pagination (`more` flag)
  * retry with backoff on 429 / 5xx / transport errors, honoring Retry-After
    and PagerDuty's `ratelimit-reset` header
  * translating HTTP failures into a small exception hierarchy the tool layer
    can turn into messages an LLM can act on
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.pagerduty.com"
PAGE_LIMIT = 100  # PagerDuty's max page size for classic pagination
# Classic pagination refuses offset+limit > 10,000. We stop well before that:
# an agent never needs thousands of records in one tool response.
DEFAULT_MAX_ITEMS = 1000


class PagerDutyError(Exception):
    """Base class for API failures."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AuthError(PagerDutyError):
    """401/403: bad token or insufficient permissions/plan."""


class NotFoundError(PagerDutyError):
    """404: the referenced object does not exist (or is not visible to the token)."""


class RateLimitError(PagerDutyError):
    """429 persisted after all retries."""


def _error_message(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error", {})
        msg = err.get("message") or resp.reason_phrase
        details = err.get("errors")
        return f"{msg} ({'; '.join(details)})" if details else msg
    except Exception:
        return resp.text[:200] or resp.reason_phrase


class PagerDutyClient:
    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 15.0,
        max_retries: int = 3,
        max_backoff: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Token token={token}",
                "Accept": "application/vnd.pagerduty+json;version=2",
                "Content-Type": "application/json",
                "User-Agent": "pagerduty-mcp/0.1",
            },
        )
        self._max_retries = max_retries
        self._max_backoff = max_backoff
        self._sleep = sleep  # injectable so tests don't actually wait

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> PagerDutyClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------ core

    def _retry_delay(self, resp: httpx.Response | None, attempt: int) -> float:
        if resp is not None:
            for header in ("retry-after", "ratelimit-reset"):
                value = resp.headers.get(header)
                if value:
                    try:
                        return min(float(value), self._max_backoff)
                    except ValueError:
                        pass
        # exponential backoff with jitter: ~0.5s, 1s, 2s, ...
        return min(0.5 * 2**attempt + random.uniform(0, 0.25), self._max_backoff)

    async def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET a path and return the decoded JSON body, retrying transient failures."""
        attempt = 0
        while True:
            resp: httpx.Response | None = None
            try:
                resp = await self._http.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt >= self._max_retries:
                    raise PagerDutyError(f"Could not reach PagerDuty: {exc}") from exc
            else:
                if resp.is_success:
                    return resp.json()
                retryable = resp.status_code == 429 or resp.status_code >= 500
                if not retryable or attempt >= self._max_retries:
                    self._raise_for(resp)

            delay = self._retry_delay(resp, attempt)
            log.warning(
                "PagerDuty GET %s failed (%s); retry %d/%d in %.1fs",
                path,
                resp.status_code if resp is not None else "transport error",
                attempt + 1,
                self._max_retries,
                delay,
            )
            await self._sleep(delay)
            attempt += 1

    @staticmethod
    def _raise_for(resp: httpx.Response) -> None:
        msg = _error_message(resp)
        code = resp.status_code
        if code in (401, 403):
            raise AuthError(msg, code)
        if code == 404:
            raise NotFoundError(msg, code)
        if code == 429:
            raise RateLimitError(msg, code)
        raise PagerDutyError(f"HTTP {code}: {msg}", code)

    async def paginate(
        self,
        path: str,
        key: str,
        params: dict[str, Any] | None = None,
        *,
        max_items: int = DEFAULT_MAX_ITEMS,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Walk offset/limit pagination.

        Returns (items, truncated). `truncated` is True when more results existed
        beyond `max_items`, so callers can tell the model the list is partial.
        """
        items: list[dict[str, Any]] = []
        offset = 0
        base = dict(params or {})
        while True:
            limit = min(PAGE_LIMIT, max_items - len(items))
            page = await self.get(path, {**base, "limit": limit, "offset": offset})
            batch = page.get(key, [])
            items.extend(batch)
            more = bool(page.get("more"))
            if not more or not batch:
                return items, False
            if len(items) >= max_items:
                return items, True
            offset += len(batch)
