"""Synchronous HTTP transport with allowlisting, pacing, and retries."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urljoin

import httpx

from fedreg_doc_harvester import package_version
from fedreg_doc_harvester.boundary import (
    BoundaryError,
    is_dotenv_example_placeholder,
    load_dotenv,
    validate_https_url,
)

ALLOWED_HOSTS = frozenset(
    {
        "www.federalregister.gov",
        "federalregister.gov",
        "www.govinfo.gov",
        "govinfo.gov",
    }
)
MAX_TRIES = 4
MAX_RETRY_AFTER = 300.0
MAX_BACKOFF = 60.0
MAX_REDIRECTS = 20

type Clock = Callable[[], float]
type Sleeper = Callable[[float], None]


class HostNotAllowed(Exception):
    """Raised when a request or redirect leaves the host allowlist."""

    def __init__(self, host: str) -> None:
        self.host = host
        super().__init__(f"host not allowed: {host or '<unknown>'}")


class TransportFailure(Exception):
    """Raised after the retry budget for a transport error is exhausted."""


def build_user_agent(version: str | None = None, contact: str | None = None) -> str:
    """Build the required User-Agent, optionally appending the contact."""
    resolved_version = version or package_version()
    if contact is not None:
        resolved_contact = contact or None
    elif "FEDREG_CONTACT" in os.environ:
        resolved_contact = os.environ["FEDREG_CONTACT"] or None
    else:
        resolved_contact = _dotenv_contact()
    agent = f"fedreg-doc-harvester/{resolved_version}"
    if resolved_contact:
        agent = f"{agent} (+{resolved_contact})"
    return agent


def _dotenv_contact() -> str | None:
    """Read the optional contact from ``.env`` without failing the command."""
    try:
        values = load_dotenv(Path(".env"))
    except BoundaryError:
        return None
    value = values.get("FEDREG_CONTACT")
    if not value or is_dotenv_example_placeholder(value):
        return None
    return value


class RateLimiter:
    """Enforce a minimum gap between any two request starts."""

    def __init__(
        self,
        min_interval: float,
        *,
        clock: Clock = time.monotonic,
        sleep: Sleeper = time.sleep,
    ) -> None:
        self.min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._last_start: float | None = None

    def wait(self) -> None:
        now = self._clock()
        if self._last_start is not None:
            remaining = self._last_start + self.min_interval - now
            if remaining > 0:
                self._sleep(remaining)
                now = self._clock()
        self._last_start = now


class HttpClient:
    """Small synchronous wrapper around httpx with the harvester policy."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        min_interval: float = 1.0,
        clock: Clock = time.monotonic,
        sleep: Sleeper = time.sleep,
        version: str | None = None,
        contact: str | None = None,
    ) -> None:
        self.user_agent = build_user_agent(version, contact)
        self.limiter = RateLimiter(min_interval, clock=clock, sleep=sleep)
        self._sleep = sleep
        self._client = httpx.Client(
            transport=transport,
            headers={"User-Agent": self.user_agent},
            timeout=httpx.Timeout(60.0, connect=10.0),
            follow_redirects=False,
            trust_env=True,
        )

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def get(self, url: str) -> httpx.Response:
        """Request a URL, following redirects and retrying transient failures."""
        return self._request(url, stream=False)

    @contextmanager
    def stream(self, url: str) -> Generator[httpx.Response]:
        """Open a streamed response after the same policy checks as ``get``."""
        response = self._request(url, stream=True)
        try:
            yield response
        finally:
            response.close()

    def _request(self, url: str, *, stream: bool) -> httpx.Response:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            self._check_host(current)
            response = self._send_with_retries(current, stream=stream)
            if response.is_redirect:
                location = response.headers.get("location")
                if location is None:
                    return response
                current = urljoin(str(response.url), location)
                response.close()
                continue
            return response
        raise TransportFailure("too many redirects")

    @staticmethod
    def _check_host(url: str) -> None:
        try:
            parsed = httpx.URL(url)
            port = parsed.port
        except httpx.InvalidURL as exc:
            raise TransportFailure(f"InvalidURL: {exc}") from exc
        if port not in (None, 443):
            raise HostNotAllowed(parsed.host or str(parsed))
        try:
            validate_https_url(
                str(parsed),
                context="request",
                allowed_hosts=ALLOWED_HOSTS,
            )
        except BoundaryError as exc:
            raise HostNotAllowed(parsed.host or str(parsed)) from exc

    def _send_with_retries(self, url: str, *, stream: bool) -> httpx.Response:
        try:
            request = self._client.build_request("GET", url)
        except httpx.InvalidURL as exc:
            raise TransportFailure(f"InvalidURL: {exc}") from exc
        for attempt in range(1, MAX_TRIES + 1):
            self.limiter.wait()
            try:
                response = self._client.send(request, stream=stream)
            except httpx.TransportError as exc:
                if attempt == MAX_TRIES:
                    raise TransportFailure(f"{type(exc).__name__}: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue

            if response.status_code == 429 or response.status_code >= 500:
                if attempt == MAX_TRIES:
                    return response
                delay = self._retry_delay(response, attempt)
                response.close()
                self._sleep(delay)
                continue
            return response

        raise TransportFailure("retry budget exhausted")

    @staticmethod
    def _backoff(attempt: int) -> float:
        return float(min(2**attempt, MAX_BACKOFF))

    @classmethod
    def _retry_delay(cls, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("retry-after")
        if retry_after is not None:
            try:
                delay = float(retry_after)
            except ValueError:
                pass
            else:
                if math.isfinite(delay):
                    return max(0.0, min(delay, MAX_RETRY_AFTER))
        return cls._backoff(attempt)
