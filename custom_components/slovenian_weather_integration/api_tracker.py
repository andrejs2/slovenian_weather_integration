"""API request tracking for the ARSO Weather integration.

Provides transparent counting of HTTP requests per domain, with rolling
hourly windows for rate monitoring. Used by diagnostic sensors to expose
API traffic in the Home Assistant UI.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlparse

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Identify ourselves to ARSO instead of the generic aiohttp/HomeAssistant agent,
# so their operators can see who is calling and how to reach us.
USER_AGENT = (
    "SlovenianWeatherIntegration "
    "(+https://github.com/andrejs2/slovenian_weather_integration)"
)

# Back-off after a failed request (timeout, connection error, HTTP 429/5xx):
# requests to that domain are skipped for BACKOFF_INITIAL, doubling on every
# further failure up to BACKOFF_MAX, and reset after the first success.
# This stops us hammering a server that is overloaded or has blocked us.
BACKOFF_INITIAL = timedelta(minutes=5)
BACKOFF_MAX = timedelta(hours=2)


class ArsoBackoffError(aiohttp.ClientConnectionError):
    """Request skipped because the domain is in back-off."""


# Domains we track individually; everything else is grouped as "other"
_KNOWN_DOMAINS = frozenset({
    "vreme.arso.gov.si",
    "meteo.arso.gov.si",
    "www.arso.gov.si",
})


@dataclass
class ApiTracker:
    """Track HTTP request counts per domain with rolling hourly window."""

    _requests: dict[str, int] = field(default_factory=dict)
    _errors: dict[str, int] = field(default_factory=dict)
    _timestamps: deque[tuple[datetime, str]] = field(default_factory=deque)
    _error_timestamps: deque[tuple[datetime, str]] = field(
        default_factory=deque
    )
    _start_time: datetime = field(default_factory=datetime.now)
    # domain -> (skip requests until, current back-off delay)
    _backoff: dict[str, tuple[datetime, timedelta]] = field(default_factory=dict)

    @staticmethod
    def _domain_from_url(url: str) -> str:
        """Extract hostname from URL, or 'unknown'."""
        return urlparse(url).hostname or "unknown"

    def record_request(self, url: str) -> None:
        """Record a successful HTTP request."""
        domain = self._domain_from_url(url)
        self._requests[domain] = self._requests.get(domain, 0) + 1
        self._timestamps.append((datetime.now(), domain))

    def record_error(self, url: str) -> None:
        """Record a failed HTTP request."""
        domain = self._domain_from_url(url)
        self._errors[domain] = self._errors.get(domain, 0) + 1
        self._error_timestamps.append((datetime.now(), domain))

    def backoff_until(self, url: str) -> datetime | None:
        """Return when back-off for the URL's domain ends, or None if not active."""
        state = self._backoff.get(self._domain_from_url(url))
        if state and state[0] > datetime.now():
            return state[0]
        return None

    def register_failure(self, url: str) -> None:
        """Start or extend back-off for the URL's domain."""
        domain = self._domain_from_url(url)
        now = datetime.now()
        state = self._backoff.get(domain)
        if state and state[0] > now:
            # Request was already in flight when back-off started; don't escalate
            return
        delay = min(state[1] * 2, BACKOFF_MAX) if state else BACKOFF_INITIAL
        self._backoff[domain] = (now + delay, delay)
        _LOGGER.warning(
            "Request to %s failed; pausing requests to %s for %s",
            url, domain, delay,
        )

    def register_success(self, url: str) -> None:
        """Clear back-off for the URL's domain."""
        domain = self._domain_from_url(url)
        if self._backoff.pop(domain, None):
            _LOGGER.info("Requests to %s succeed again; back-off cleared", domain)

    @property
    def backoff_by_domain(self) -> dict[str, str]:
        """Return active back-off end times (ISO) keyed by domain."""
        now = datetime.now()
        return {
            domain: until.isoformat(timespec="seconds")
            for domain, (until, _) in self._backoff.items()
            if until > now
        }

    def _cleanup(self) -> None:
        """Remove timestamps older than 1 hour."""
        cutoff = datetime.now() - timedelta(hours=1)
        while self._timestamps and self._timestamps[0][0] < cutoff:
            self._timestamps.popleft()
        while self._error_timestamps and self._error_timestamps[0][0] < cutoff:
            self._error_timestamps.popleft()

    @property
    def requests_per_hour(self) -> int:
        """Return number of requests in the last 60 minutes."""
        self._cleanup()
        return len(self._timestamps)

    @property
    def errors_per_hour(self) -> int:
        """Return number of errors in the last 60 minutes."""
        self._cleanup()
        return len(self._error_timestamps)

    @property
    def total_requests(self) -> int:
        """Return cumulative request count since startup."""
        return sum(self._requests.values())

    @property
    def total_errors(self) -> int:
        """Return cumulative error count since startup."""
        return sum(self._errors.values())

    @property
    def requests_by_domain(self) -> dict[str, int]:
        """Return cumulative request counts keyed by domain."""
        return dict(self._requests)

    @property
    def errors_by_domain(self) -> dict[str, int]:
        """Return cumulative error counts keyed by domain."""
        return dict(self._errors)

    @property
    def hourly_by_domain(self) -> dict[str, int]:
        """Return last-hour request counts keyed by domain."""
        self._cleanup()
        result: dict[str, int] = {}
        for _, domain in self._timestamps:
            result[domain] = result.get(domain, 0) + 1
        return result

    @property
    def uptime_hours(self) -> float:
        """Return hours since tracker was created."""
        delta = datetime.now() - self._start_time
        return round(delta.total_seconds() / 3600, 1)


class _TrackedContextManager:
    """Async context manager wrapper that records requests in ApiTracker."""

    __slots__ = ("_cm", "_url", "_tracker", "_entered")

    def __init__(self, cm, url: str, tracker: ApiTracker) -> None:
        self._cm = cm
        self._url = url
        self._tracker = tracker
        self._entered = False

    async def __aenter__(self):
        self._tracker.record_request(self._url)
        self._entered = True
        try:
            response = await self._cm.__aenter__()
        except (Exception, asyncio.CancelledError):
            # CancelledError: callers wrap requests in asyncio.timeout()
            self._tracker.record_error(self._url)
            self._tracker.register_failure(self._url)
            raise
        if response.status == 429 or response.status >= 500:
            self._tracker.register_failure(self._url)
        else:
            self._tracker.register_success(self._url)
        return response

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            self._tracker.record_error(self._url)
            # Network trouble while reading the body (not e.g. a parse error)
            if issubclass(
                exc_type, (aiohttp.ClientError, TimeoutError, asyncio.CancelledError)
            ):
                self._tracker.register_failure(self._url)
        return await self._cm.__aexit__(exc_type, exc_val, exc_tb)


class _SkippedContextManager:
    """Context manager that fails immediately while a domain is in back-off."""

    __slots__ = ("_url", "_until")

    def __init__(self, url: str, until: datetime) -> None:
        self._url = url
        self._until = until

    async def __aenter__(self):
        raise ArsoBackoffError(
            f"Skipping {self._url}: back-off until "
            f"{self._until.isoformat(timespec='seconds')}"
        )

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


class TrackedClientSession:
    """Wrapper around aiohttp.ClientSession that counts requests per domain.

    Only intercepts ``.get()`` (the only HTTP method this integration uses).
    All other attributes are delegated to the underlying session.
    """

    __slots__ = ("_session", "_tracker")

    def __init__(self, session, tracker: ApiTracker) -> None:
        self._session = session
        self._tracker = tracker

    def get(self, url, **kwargs):
        """Wrap session.get() with request tracking and back-off."""
        until = self._tracker.backoff_until(url)
        if until is not None:
            return _SkippedContextManager(url, until)
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("User-Agent", USER_AGENT)
        kwargs["headers"] = headers
        return _TrackedContextManager(
            self._session.get(url, **kwargs), url, self._tracker
        )

    @property
    def tracker(self) -> ApiTracker:
        """Return the tracker counting this session's requests."""
        return self._tracker

    def __getattr__(self, name):
        """Delegate everything else to the real session."""
        return getattr(self._session, name)


_SESSION_KEY = "tracked_session"


def async_get_tracked_session(hass) -> TrackedClientSession:
    """Return the integration-wide tracked session.

    One tracker is shared by every config entry, the config flow and the image
    entities, so the API sensors show (and back-off applies to) all traffic
    this integration sends to ARSO - which is what ARSO sees from the IP.
    """
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    from .const import DOMAIN

    store = hass.data.setdefault(DOMAIN, {})
    session = store.get(_SESSION_KEY)
    if session is None:
        session = TrackedClientSession(async_get_clientsession(hass), ApiTracker())
        store[_SESSION_KEY] = session
    return session
