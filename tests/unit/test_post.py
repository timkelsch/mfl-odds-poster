"""Unit tests for the post_odds lambda."""
import datetime as dt
import logging

import pytest
import requests

import post

UTC = dt.timezone.utc


class _FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, payload: dict | None = None, status: int = 200,
                 text: str = "", cookies: dict | None = None) -> None:
        self._payload = payload or {}
        self.status_code = status
        self.text = text
        self.cookies = cookies or {}
        self.url = "https://example.test/"
        self.reason = "OK"

    def raise_for_status(self) -> None:
        """Mimic requests: raise on 4xx/5xx."""
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error")

    def json(self) -> dict:
        """Return the canned payload."""
        return self._payload


@pytest.mark.parametrize("today, expected", [
    (dt.date(2026, 9, 9), 2026),
    (dt.date(2026, 12, 30), 2026),
    (dt.date(2027, 1, 15), 2026),
    (dt.date(2027, 2, 28), 2026),
    (dt.date(2027, 3, 1), 2027),
])
def test_get_season_year(today: dt.date, expected: int) -> None:
    """Jan/Feb belong to the previous season."""
    assert post.get_season_year(today) == expected


def test_login_retries_until_cookie_and_never_logs_it(monkeypatch: pytest.MonkeyPatch,
                                                      caplog: pytest.LogCaptureFixture) -> None:
    """A 200 without a cookie is a failed attempt; the cookie never hits the logs."""
    monkeypatch.setattr(post, "get_config", lambda key: key)
    monkeypatch.setattr(post.time, "sleep", lambda _s: None)
    attempts = [
        _FakeResponse(status=200, text="<status>Bad password</status>"),
        _FakeResponse(status=200, cookies={"MFL_USER_ID": "s3cr3t-cookie"}),
    ]
    monkeypatch.setattr(post.requests, "post", lambda *_a, **_k: attempts.pop(0))
    with caplog.at_level(logging.INFO):
        assert post.login() == "s3cr3t-cookie"
    assert "s3cr3t-cookie" not in caplog.text


def test_login_gives_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exhausting retries raises rather than calling sys.exit."""
    monkeypatch.setattr(post, "get_config", lambda key: key)
    monkeypatch.setattr(post.time, "sleep", lambda _s: None)
    monkeypatch.setattr(post.requests, "post", lambda *_a, **_k: _FakeResponse(status=500))
    with pytest.raises(RuntimeError, match="login failed"):
        post.login()


def test_get_host_reads_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The league export's baseURL is returned verbatim."""
    monkeypatch.setattr(post.requests, "get",
                        lambda *_a, **_k: _FakeResponse({"league": {"baseURL": "https://www46.example"}}))
    assert post.get_host("22744") == "https://www46.example"


def test_get_host_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed export raises instead of returning None."""
    monkeypatch.setattr(post.requests, "get", lambda *_a, **_k: _FakeResponse(status=503))
    with pytest.raises(RuntimeError, match="Cannot obtain MFL API host"):
        post.get_host("22744")


def test_post_rejected_by_mfl_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """MFL returns HTTP 200 with an XML error body; treat it as failure."""
    monkeypatch.setattr(post.time, "sleep", lambda _s: None)
    rejected = _FakeResponse(status=200, text='<?xml version="1.0"?>\n<error>Invalid League ID</error>')
    monkeypatch.setattr(post.requests, "get", lambda *_a, **_k: rejected)
    with pytest.raises(RuntimeError, match="Invalid League ID"):
        post.build_http_get_request("https://www46.example/2026/import", "cookie", {})


def test_post_success_returns_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean 200 is returned to the caller."""
    ok = _FakeResponse(status=200, text='{"status": "OK"}')
    monkeypatch.setattr(post.requests, "get", lambda *_a, **_k: ok)
    assert post.build_http_get_request("https://www46.example/2026/import", "cookie", {}) is ok


@pytest.mark.parametrize("event", [
    {},
    {"body": "odds"},
    {"subject": "Week 1: Three-Leg Parlay"},
    {"subject": "Week 1: Three-Leg Parlay", "body": ""},
    {"subject": "", "body": "odds"},
    None,
])
def test_lambda_handler_requires_subject_and_body(event: dict | None) -> None:
    """A malformed event fails fast, before logging in: never post an empty thread."""
    with pytest.raises(ValueError):
        post.lambda_handler(event, None)


class _FakeSsm:
    """Records GetParameter calls and returns a canned JSON config."""

    def __init__(self, value: str) -> None:
        self.value = value
        self.calls: list[dict] = []

    def get_parameter(self, **kwargs) -> dict:
        """Mimic ssm.get_parameter."""
        self.calls.append(kwargs)
        return {"Parameter": {"Value": self.value}}


def test_get_config_reads_decrypted_ssm_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Config comes from the SecureString named in CONFIG_PARAMETER_NAME."""
    fake = _FakeSsm('{"mfl-username": "u", "mfl-password": "p"}')
    monkeypatch.setenv("CONFIG_PARAMETER_NAME", "/mfl-odds")
    monkeypatch.setattr(post.boto3, "client", lambda service: fake if service == "ssm" else None)
    assert post.get_config("mfl-username") == "u"
    assert fake.calls == [{"Name": "/mfl-odds", "WithDecryption": True}]


def test_get_config_requires_parameter_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """No parameter name configured fails loudly."""
    monkeypatch.delenv("CONFIG_PARAMETER_NAME", raising=False)
    with pytest.raises(KeyError, match="CONFIG_PARAMETER_NAME"):
        post.get_config("mfl-username")


def _stub_handler_io(monkeypatch: pytest.MonkeyPatch) -> list:
    """Stub login/host/post; return the list that captures (url, query)."""
    sent: list = []
    monkeypatch.setattr(post, "login", lambda: "cookie")
    monkeypatch.setattr(post, "get_host", lambda league_id: f"https://host-for-{league_id}")

    def fake_post(url: str, _cookie: str, query: dict) -> _FakeResponse:
        sent.append((url, query))
        return _FakeResponse(status=200, text='{"status": "OK"}')

    monkeypatch.setattr(post, "build_http_get_request", fake_post)
    return sent


def test_lambda_handler_posts_to_configured_league(monkeypatch: pytest.MonkeyPatch) -> None:
    """LEAGUE_ID / FRANCHISE_ID from the env drive the host lookup and the import query."""
    monkeypatch.setenv("LEAGUE_ID", "22744")
    monkeypatch.setenv("FRANCHISE_ID", "0008")
    sent = _stub_handler_io(monkeypatch)
    monkeypatch.setattr(post, "YEAR", 2026)
    result = post.lambda_handler({"subject": "Wild Card: Pick'em", "body": "odds"}, None)
    (url, query), = sent
    assert url.startswith("https://host-for-22744/")
    assert query["L"] == "22744"
    assert query["FRANCHISE_ID"] == "0008"
    assert query["BODY"] == "odds"
    # The subject is whatever gather decided; the poster has no calendar of its own.
    assert query["SUBJECT"] == "Wild Card: Pick'em"
    assert result["statusCode"] == 200
    assert result["league_url"] == "https://host-for-22744/2026/home/22744"


def test_poster_has_no_calendar_or_schedule_api() -> None:
    """Week and round logic lives in gather only; the lapsed RapidAPI schedule call is gone."""
    for name in ("get_current_nfl_week", "get_current_nfl_season_first_day",
                 "fetch_season_first_day_from_api", "get_week_start_end", "NFL_API_URL"):
        assert not hasattr(post, name), name


@pytest.mark.parametrize("missing", ["LEAGUE_ID", "FRANCHISE_ID"])
def test_lambda_handler_has_no_league_default(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    """A missing league/franchise must never fall back to the prod league."""
    monkeypatch.setenv("LEAGUE_ID", "22744")
    monkeypatch.setenv("FRANCHISE_ID", "0008")
    monkeypatch.delenv(missing)
    sent = _stub_handler_io(monkeypatch)
    with pytest.raises(KeyError, match=missing):
        post.lambda_handler({"subject": "Week 1: Three-Leg Parlay", "body": "odds"}, None)
    assert sent == []
