"""Browse API quota policy for the saved-search watcher.

eBay meters Browse calls (search pages and getItem) against a daily allowance
per application. Every saved search, every aspect check, every seed and every
ad-hoc export or dry run draws on the same pool. When it runs out, every call
fails with HTTP 429 / errorId 2001 until the window resets around midnight
Pacific. Before this module that meant a Slack failure post from every 5-minute
tick for the rest of the evening.

The policy has three modes, decided from eBay's own ``getRateLimits`` reading:

* ``normal``: plenty left. Searches run as configured.
* ``conserve``: under ``CONSERVE_BELOW_FRACTION`` of the allowance left.
  Searches run half as often, price-drop sweeps are skipped, and aspect checks
  are capped at ``CONSERVE_VERIFY_BUDGET`` per search, so the remainder
  stretches toward the reset instead of running out mid-evening.
* ``pause``: under ``PAUSE_BELOW_CALLS`` left, or a 429 seen. No Browse calls
  until the reset. One Slack line when the pause starts and one when it ends.

A small reserve stays untouched at the pause threshold so a manual
``preview-search`` or the Slack bot still has calls to work with.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, timezone
from typing import Literal

from ..clients.ebay.errors import EbayApiError
from ..clients.ebay.rate_limits import RateLimit

# eBay's errorId for "The request limit has been reached for the resource."
QUOTA_ERROR_ID = 2001
# ebay_rest's error number for an HTTP 429 (99000 + status).
QUOTA_ERROR_NUMBER = 99429
# ebay_rest numbers worth one retry: the OAuth token call failing (96001),
# and eBay-side 5xx answers. A bad request or a quota error is not retried.
TRANSIENT_ERROR_NUMBERS = frozenset({96001, 99500, 99502, 99503, 99504})

CONSERVE_BELOW_FRACTION = 0.15
PAUSE_BELOW_CALLS = 50
CONSERVE_VERIFY_BUDGET = 5
CONSERVE_INTERVAL_FACTOR = 2

# eBay's daily windows reset at midnight Pacific. Used when no getRateLimits
# reading says otherwise.
PACIFIC = "America/Los_Angeles"

Mode = Literal["normal", "conserve", "pause"]


@dataclass(frozen=True)
class QuotaDecision:
    mode: Mode
    reading: RateLimit | None = None

    @property
    def conserve(self) -> bool:
        return self.mode == "conserve"


def decide(reading: RateLimit | None) -> QuotaDecision:
    """Which mode a run should use, given the latest allowance reading.

    No reading (getRateLimits failed or returned nothing) runs normally: the
    429 handling still catches an exhausted allowance, it just costs one call.
    """
    if reading is None:
        return QuotaDecision("normal")
    if reading.remaining < PAUSE_BELOW_CALLS:
        return QuotaDecision("pause", reading)
    if reading.fraction_left < CONSERVE_BELOW_FRACTION:
        return QuotaDecision("conserve", reading)
    return QuotaDecision("normal", reading)


def is_quota_error(exc: BaseException) -> bool:
    """True for eBay's daily-allowance 429 (errorId 2001)."""
    if not isinstance(exc, EbayApiError):
        return False
    return exc.error_id == QUOTA_ERROR_ID or exc.number == QUOTA_ERROR_NUMBER


def is_transient_error(exc: BaseException) -> bool:
    """True for failures a single retry a few seconds later usually clears."""
    return isinstance(exc, EbayApiError) and exc.number in TRANSIENT_ERROR_NUMBERS


def _pacific():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(PACIFIC)
    except Exception:  # noqa: BLE001 - no tz database: PST is close enough
        return timezone(timedelta(hours=-8), "PST")


def next_reset(now: datetime, reading: RateLimit | None = None) -> datetime:
    """When the allowance comes back: eBay's own reset time if it is in the
    future, else the next midnight Pacific."""
    if reading is not None and reading.reset is not None and reading.reset > now:
        return reading.reset
    local = now.astimezone(_pacific())
    midnight = datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=local.tzinfo)
    return midnight.astimezone(now.tzinfo or UTC)


def format_pacific(when: datetime) -> str:
    """``12:00 AM PST`` style, for Slack lines."""
    # %I zero-pads and "%-I" is not portable to Windows, where the watcher
    # also runs; strip the pad by hand.
    return when.astimezone(_pacific()).strftime("%I:%M %p %Z").lstrip("0")


def describe_error(exc: BaseException, *, limit: int = 300) -> str:
    """One short line for Slack and the run state, not a dump of HTTP headers.

    eBay errors become ``HTTP 429 · errorId 2001 · Too many requests.``;
    anything else is the first line of its message.
    """
    if isinstance(exc, EbayApiError) and (exc.errors or exc.number):
        parts: list[str] = []
        if exc.number and exc.number >= 99000:
            parts.append(f"HTTP {exc.number - 99000}")
        elif exc.number:
            parts.append(f"error {exc.number}")
        first = exc.errors[0] if exc.errors else {}
        if first.get("errorId") is not None:
            parts.append(f"errorId {first['errorId']}")
        message = first.get("message") or exc.reason or ""
        long_message = first.get("longMessage")
        if long_message and long_message != message:
            message = f"{message} {long_message}".strip()
        if not first and not exc.errors:
            # A token or connection failure: no errors array, the SDK's own
            # message says what happened.
            message = _first_line(str(exc)) or message
        if message:
            parts.append(message)
        text = " · ".join(parts)
    else:
        text = _first_line(str(exc)) or type(exc).__name__
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""
