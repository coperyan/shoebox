"""How much of an eBay API's call allowance is left, from eBay's own count.

Wraps the Developer Analytics ``getRateLimits`` call. It reports, per API
resource, the call limit for the current window, how many calls remain, and
when the window resets. The saved-search watcher reads it before each run so it
can slow down as the Browse allowance runs low, instead of finding out from a
wall of 429s.

The call is authorised with the application token, like Browse. It belongs to
the Developer Analytics API rather than Browse, so checking does not spend the
Browse allowance being checked.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .session import EbaySession

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimit:
    """One resource's allowance in the current window."""

    resource: str
    limit: int
    remaining: int
    reset: datetime | None = None
    time_window_seconds: int | None = None

    @property
    def fraction_left(self) -> float:
        return self.remaining / self.limit if self.limit > 0 else 1.0


def _get(raw: dict[str, Any], snake: str, camel: str) -> Any:
    """ebay_rest snake-cases response keys; tolerate eBay's raw camelCase too."""
    return raw.get(snake, raw.get(camel))


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_rate_limits(payload: Any, *, api_name: str | None = None) -> list[RateLimit]:
    """Flatten a ``getRateLimits`` response into one entry per resource rate.

    ``api_name`` keeps only APIs of that name (case-insensitive): eBay filters
    on it server-side already, but its casing in the response ("Browse") does
    not always match the query value ("browse").
    """
    if not isinstance(payload, dict):
        return []
    out: list[RateLimit] = []
    for api in _get(payload, "rate_limits", "rateLimits") or []:
        if not isinstance(api, dict):
            continue
        name = str(_get(api, "api_name", "apiName") or "")
        if api_name and name.lower() != api_name.lower():
            continue
        for resource in api.get("resources") or []:
            if not isinstance(resource, dict):
                continue
            for rate in resource.get("rates") or []:
                if not isinstance(rate, dict):
                    continue
                limit = _int(rate.get("limit"))
                remaining = _int(rate.get("remaining"))
                if limit is None or remaining is None:
                    continue
                out.append(
                    RateLimit(
                        resource=str(resource.get("name") or name),
                        limit=limit,
                        remaining=max(remaining, 0),
                        reset=_when(rate.get("reset")),
                        time_window_seconds=_int(_get(rate, "time_window", "timeWindow")),
                    )
                )
    return out


def tightest(limits: list[RateLimit]) -> RateLimit | None:
    """The resource closest to running out, or None for an empty list.

    The watcher spends calls on more than one Browse resource (search and
    getItem), and which resource name eBay meters them under is not something
    to rely on, so the most-constrained one decides.
    """
    return min(limits, key=lambda r: (r.fraction_left, r.remaining), default=None)


class RateLimitsClient:
    def __init__(self, session: EbaySession):
        self.api = session.api

    def get(self, *, api_context: str, api_name: str) -> list[RateLimit]:
        payload = self.api.developer_analytics_get_rate_limits(
            api_context=api_context, api_name=api_name
        )
        limits = parse_rate_limits(payload, api_name=api_name)
        if not limits:
            logger.warning("getRateLimits returned nothing for %s/%s", api_context, api_name)
        return limits

    def browse(self) -> RateLimit | None:
        """The tightest Browse API allowance, or None if eBay reported none."""
        return tightest(self.get(api_context="buy", api_name="browse"))
