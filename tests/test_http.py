"""HTTP transport contract: user agent, allowlist, pacing, retries."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import fedreg_doc_harvester.http as http_module
from fedreg_doc_harvester.http import (
    ALLOWED_HOSTS,
    HostNotAllowed,
    HttpClient,
    RateLimiter,
    TransportFailure,
    build_user_agent,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SleepRecorder:
    def __init__(self, clock: FakeClock | None = None) -> None:
        self.calls: list[float] = []
        self.clock = clock

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.clock is not None:
            self.clock.advance(seconds)


def test_user_agent_without_contact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FEDREG_CONTACT", raising=False)
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3"


def test_user_agent_with_contact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEDREG_CONTACT", "ops@example.org")
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3 (+ops@example.org)"


def test_user_agent_reads_dotenv_contact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FEDREG_CONTACT", raising=False)
    (tmp_path / ".env").write_text("FEDREG_CONTACT=ops@acme.test\n", encoding="utf-8")
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3 (+ops@acme.test)"


def test_user_agent_process_env_wins_over_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FEDREG_CONTACT", "ops@env.test")
    (tmp_path / ".env").write_text("FEDREG_CONTACT=ops@dotenv.test\n", encoding="utf-8")
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3 (+ops@env.test)"


def test_user_agent_empty_process_env_suppresses_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FEDREG_CONTACT", "")
    (tmp_path / ".env").write_text("FEDREG_CONTACT=ops@dotenv.test\n", encoding="utf-8")
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3"


def test_user_agent_ignores_placeholder_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FEDREG_CONTACT", raising=False)
    (tmp_path / ".env").write_text("FEDREG_CONTACT=you@example.com\n", encoding="utf-8")
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3"


def test_user_agent_filters_injected_placeholder_dotenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FEDREG_CONTACT", raising=False)

    def fake_load_dotenv(_path: Path) -> dict[str, str]:
        return {"FEDREG_CONTACT": "you@example.com"}

    monkeypatch.setattr(http_module, "load_dotenv", fake_load_dotenv)
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3"


def test_user_agent_ignores_invalid_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FEDREG_CONTACT", raising=False)
    (tmp_path / ".env").write_text('FEDREG_CONTACT="unclosed\n', encoding="utf-8")
    assert build_user_agent("1.2.3") == "fedreg-doc-harvester/1.2.3"


def test_client_uses_user_agent_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FEDREG_CONTACT", "ops@example.org")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, text="ok")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        version="9.9.9",
    )
    response = client.get("https://www.federalregister.gov/api/v1/documents.json")
    assert response.status_code == 200
    assert seen == ["fedreg-doc-harvester/9.9.9 (+ops@example.org)"]
    client.close()


def test_rate_limiter_spaces_request_starts() -> None:
    clock = FakeClock()
    sleep = SleepRecorder(clock)
    limiter = RateLimiter(2.5, clock=clock, sleep=sleep)

    limiter.wait()
    assert sleep.calls == []

    limiter.wait()
    assert sleep.calls == [2.5]

    clock.advance(1.0)
    limiter.wait()
    assert sleep.calls == [2.5, 1.5]


def test_client_rate_limit_is_global_across_hosts() -> None:
    clock = FakeClock()
    sleep = SleepRecorder(clock)
    handlers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        handlers.append(str(request.url))
        return httpx.Response(200, text="ok")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=3,
        clock=clock,
        sleep=sleep,
    )
    client.get("https://www.federalregister.gov/a")
    client.get("https://www.govinfo.gov/b")
    assert sleep.calls == [3]
    assert len(handlers) == 2
    client.close()


def test_retry_on_429_honors_retry_after() -> None:
    clock = FakeClock()
    sleep = SleepRecorder(clock)
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text="ok")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        clock=clock,
        sleep=sleep,
    )
    response = client.get("https://www.federalregister.gov/api/v1/documents.json")
    assert response.status_code == 200
    assert len(attempts) == 2
    assert sleep.calls == [7.0]
    client.close()


@pytest.mark.parametrize("retry_after", ["nan", "inf", "-inf"])
def test_non_finite_retry_after_falls_back_to_backoff(retry_after: str) -> None:
    sleep = SleepRecorder()
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(503, headers={"Retry-After": retry_after})
        return httpx.Response(200, text="ok")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=sleep,
    )
    response = client.get("https://www.federalregister.gov/api/v1/documents.json")
    assert response.status_code == 200
    assert len(attempts) == 2
    assert sleep.calls == [2]
    client.close()


def test_retry_on_5xx_honors_retry_after() -> None:
    sleep = SleepRecorder()
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(503, headers={"Retry-After": "11"})
        return httpx.Response(200, text="ok")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=sleep,
    )
    response = client.get("https://www.federalregister.gov/api/v1/documents.json")
    assert response.status_code == 200
    assert len(attempts) == 2
    assert sleep.calls == [11.0]
    client.close()


def test_retry_on_5xx_uses_exponential_backoff() -> None:
    clock = FakeClock()
    sleep = SleepRecorder(clock)
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(503, text="nope")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        clock=clock,
        sleep=sleep,
    )
    response = client.get("https://www.federalregister.gov/api/v1/documents.json")
    assert response.status_code == 503
    assert len(attempts) == 4
    assert sleep.calls == [2, 4, 8]
    client.close()


def test_no_retry_on_404() -> None:
    attempts: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        return httpx.Response(404, text="missing")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    response = client.get("https://www.federalregister.gov/missing")
    assert response.status_code == 404
    assert len(attempts) == 1
    client.close()


def test_transport_error_is_retried_then_raised() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectError("boom", request=request)

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(TransportFailure):
        client.get("https://www.federalregister.gov/api/v1/documents.json")
    assert len(attempts) == 4
    client.close()


def test_disallowed_host_is_rejected_before_request() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text="should not happen")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(HostNotAllowed, match=r"host not allowed: evil\.example"):
        client.get("https://evil.example/data")
    assert calls == []
    client.close()


def test_embedded_credentials_are_rejected_before_request() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text="should not happen")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(HostNotAllowed):
        client.get("https://user:pass@www.federalregister.gov/data")
    assert calls == []
    client.close()


def test_disallowed_port_is_rejected_before_request() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text="should not happen")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(HostNotAllowed):
        client.get("https://www.federalregister.gov:8443/data")
    assert calls == []
    client.close()


def test_explicit_https_port_443_is_allowed() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text="ok")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    response = client.get("https://www.federalregister.gov:443/data")
    assert response.status_code == 200
    assert calls == [1]
    client.close()


def test_invalid_url_is_a_transport_failure() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text="should not happen")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(TransportFailure, match="InvalidURL"):
        client.get("https://[::1")
    assert calls == []
    client.close()


def test_invalid_port_text_is_a_transport_failure() -> None:
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, text="should not happen")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(TransportFailure, match="InvalidURL"):
        client.get("https://www.federalregister.gov:bad/data")
    assert calls == []
    client.close()


def test_disallowed_redirect_hop_is_rejected() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "www.federalregister.gov":
            return httpx.Response(
                302,
                headers={"Location": "https://evil.example/steal"},
            )
        return httpx.Response(200, text="should not happen")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    with pytest.raises(HostNotAllowed, match=r"host not allowed: evil\.example"):
        client.get("https://www.federalregister.gov/start")
    assert calls == ["https://www.federalregister.gov/start"]
    client.close()


def test_allowed_redirect_hop_is_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "www.federalregister.gov":
            return httpx.Response(
                302,
                headers={
                    "Location": (
                        "https://www.govinfo.gov/content/pkg/FR-2026-11-20/pdf/2026-23619.pdf"
                    )
                },
            )
        return httpx.Response(200, content=b"%PDF-1.4\n")

    client = HttpClient(
        transport=httpx.MockTransport(handler),
        min_interval=0,
        sleep=lambda _: None,
    )
    response = client.get("https://www.federalregister.gov/start")
    assert response.status_code == 200
    assert len(calls) == 2
    assert response.content.startswith(b"%PDF-")
    client.close()


def test_allowlist_contains_exact_hosts() -> None:
    assert (
        frozenset(
            {
                "www.federalregister.gov",
                "federalregister.gov",
                "www.govinfo.gov",
                "govinfo.gov",
            }
        )
        == ALLOWED_HOSTS
    )
