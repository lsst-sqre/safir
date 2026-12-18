"""Tests for Sentry helpers."""

import json
import logging
import threading
from datetime import timedelta
from typing import override
from unittest.mock import ANY

import pytest
import sentry_sdk
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sentry_sdk import logger as sentry_logger
from sentry_sdk.integrations.logging import LoggingIntegration

from safir.sentry import duration, initialize_sentry, report_exception
from safir.slack.blockkit import SentryEventInfo, SlackException
from safir.slack.webhook import SlackIgnoredException, SlackWebhookClient
from safir.testing.sentry import Captured, capture_sentry
from safir.testing.slack._mocks import MockSlackWebhook


class SomeError(SlackException):
    """An exception type to test before_send handling."""

    def __init__(self, woo: str, bar: str, user: str | None = None) -> None:
        super().__init__(message="Boom!", user=user)
        self.woo = woo
        self.bar = bar
        self.user = user

    @override
    def to_sentry(self) -> SentryEventInfo:
        info = super().to_sentry()
        info.tags["woo"] = self.woo
        info.contexts["foo"] = {"bar": self.bar}
        return info


def test_env_fingerprint_before_send(
    sentry_fingerprint_items: Captured,
) -> None:
    sentry_sdk.capture_exception(Exception("some error"))
    (error,) = sentry_fingerprint_items.errors
    assert error["fingerprint"] == ["{{ default }}", "some_env"]


def test_sentry_exception_before_send(
    sentry_exception_items: Captured,
) -> None:
    exc = SomeError(woo="hoo", bar="baz", user="someuser")

    sentry_sdk.capture_exception(exc)

    (error,) = sentry_exception_items.errors
    assert error["contexts"]["foo"] == {"bar": "baz"}
    assert error["tags"] == {"woo": "hoo"}
    assert error["user"]["username"] == "someuser"


def test_combined_before_send(sentry_combo_items: Captured) -> None:
    exc = SomeError(woo="hoo", bar="baz", user="someuser")

    sentry_sdk.capture_exception(exc)

    (error,) = sentry_combo_items.errors
    assert error["contexts"]["foo"] == {"bar": "baz"}
    assert error["fingerprint"] == ["{{ default }}", "some_env"]
    assert error["tags"] == {"woo": "hoo"}
    assert error["user"]["username"] == "someuser"


@pytest.mark.asyncio
async def test_report_exception_both(
    mock_slack: MockSlackWebhook, sentry_combo_items: Captured
) -> None:
    logger = structlog.get_logger(__file__)
    client = SlackWebhookClient(mock_slack.url, "App", logger)
    exc = SomeError(woo="hoo", bar="baz", user="someuser")

    await report_exception(exc, slack_client=client)

    assert mock_slack.messages == [
        {
            "blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "Error in App: Boom!",
                        "verbatim": True,
                    },
                },
                {
                    "type": "section",
                    "fields": [
                        {
                            "type": "mrkdwn",
                            "text": "*Exception type*\nSomeError",
                            "verbatim": True,
                        },
                        {
                            "type": "mrkdwn",
                            "text": ANY,
                            "verbatim": True,
                        },
                        {
                            "type": "mrkdwn",
                            "text": "*User*\nsomeuser",
                            "verbatim": True,
                        },
                    ],
                },
                {"type": "divider"},
            ]
        }
    ]

    (error,) = sentry_combo_items.errors
    assert error["contexts"]["foo"] == {"bar": "baz"}
    assert error["fingerprint"] == ["{{ default }}", "some_env"]
    assert error["tags"] == {"woo": "hoo"}
    assert error["user"]["username"] == "someuser"


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.asyncio
async def test_report_exception_sentry_only(
    mock_slack: MockSlackWebhook, sentry_combo_items: Captured
) -> None:
    exc = SomeError(woo="hoo", bar="baz", user="someuser")

    await report_exception(exc, slack_client=None)

    assert mock_slack.messages == []

    (error,) = sentry_combo_items.errors
    assert error["contexts"]["foo"] == {"bar": "baz"}
    assert error["fingerprint"] == ["{{ default }}", "some_env"]
    assert error["tags"] == {"woo": "hoo"}
    assert error["user"]["username"] == "someuser"


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.asyncio
async def test_report_exception_ignores(
    mock_slack: MockSlackWebhook, sentry_combo_items: Captured
) -> None:
    class IgnoredError(SlackIgnoredException):
        pass

    logger = structlog.get_logger(__file__)
    client = SlackWebhookClient(mock_slack.url, "App", logger)
    exc = IgnoredError()

    await report_exception(exc, slack_client=client)

    assert mock_slack.messages == []
    assert sentry_combo_items.errors == []


@pytest.fixture
def sentry_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set the environment variables that initialize_sentry uses."""
    monkeypatch.setenv("SENTRY_DSN", "https://key@sentry.example.com/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "some_env")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "1")


def make_failing_request() -> None:
    """Make a request with secrets everywhere to a handler that fails."""
    app = FastAPI()

    @app.post("/fail/{name}")
    async def fail(name: str, request: Request) -> None:
        body = await request.json()
        password = body["password"]
        cookie = request.cookies["gafaelfawr"]
        harmless = "harmless-local"
        raise ValueError(f"{len(password)} {len(cookie)} {len(harmless)}")

    client = TestClient(app, raise_server_exceptions=False)
    r = client.post(
        "/fail/foo",
        params={"token": "secret-query", "color": "harmless-query"},
        json={"password": "secret-body"},
        headers={
            "Authorization": "Bearer secret-header",
            "Cookie": "gafaelfawr=secret-cookie",
            "X-Auth-Request-User": "secret-user",
            "X-Forwarded-For": "192.0.2.1",
        },
    )
    assert r.status_code == 500


def test_spans(sentry_combo_items: Captured) -> None:
    assert sentry_combo_items.spans == []

    with sentry_sdk.start_span(name="parent"):
        with sentry_sdk.start_span(
            name="child", attributes={"sentry.op": "some.op", "count": 2}
        ):
            pass

    child, parent = sentry_combo_items.spans
    assert parent["name"] == "parent"
    assert parent["is_segment"]
    assert child["name"] == "child"
    assert child["parent_span_id"] == parent["span_id"]
    assert child["attributes"]["sentry.op"] == "some.op"
    assert child["attributes"]["count"] == 2

    # Reading spans again should not lose or duplicate any.
    with sentry_sdk.start_span(name="another"):
        pass
    names = [s["name"] for s in sentry_combo_items.spans]
    assert names == ["child", "parent", "another"]
    assert sentry_combo_items.errors == []


def test_logs_and_metrics(sentry_combo_items: Captured) -> None:
    sentry_logger.info("Hello {name}", name="world")
    sentry_sdk.metrics.count("things", 2, attributes={"color": "blue"})

    (log,) = sentry_combo_items.logs
    assert log["body"] == "Hello world"
    assert log["severity_text"] == "info"
    assert log["attributes"]["sentry.message.parameter.name"] == "world"

    (metric,) = sentry_combo_items.metrics
    assert metric["name"] == "things"
    assert metric["type"] == "counter"
    assert metric["value"] == 2
    assert metric["attributes"]["color"] == "blue"


@pytest.mark.asyncio
async def test_no_threads() -> None:
    """Nothing Sentry does in a request starts a background thread."""
    app = FastAPI()

    @app.get("/")
    async def handler() -> None:
        sentry_logger.info("log")
        sentry_sdk.metrics.count("metric", 1)
        raise ValueError("error")

    threads = set(threading.enumerate())
    with capture_sentry(traces_sample_rate=1.0) as captured:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.get("/")
            assert r.status_code == 500
        assert set(threading.enumerate()) == threads
    assert captured.spans
    assert len(captured.logs) == 1
    assert len(captured.metrics) == 1
    assert len(captured.errors) == 1


@pytest.mark.usefixtures("sentry_env")
def test_capture_initialize_sentry(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_sentry(initialize_sentry, release="1.0.0") as captured:
        sentry_sdk.capture_exception(SomeError("woo", "bar"))
    (error,) = captured.errors
    assert error["release"] == "1.0.0"
    assert error["environment"] == "some_env"
    assert error["tags"] == {"woo": "woo"}
    assert not sentry_sdk.get_client().is_active()

    # Without a DSN, initialize_sentry does nothing.
    monkeypatch.delenv("SENTRY_DSN")
    with pytest.raises(RuntimeError, match="not initialized"):
        with capture_sentry(initialize_sentry, release="1.0.0"):
            pass


def test_duration(sentry_combo_items: Captured) -> None:
    with sentry_sdk.start_span(name="span") as span:
        first = duration(span)
        assert timedelta(seconds=0) <= first < timedelta(seconds=5)
        assert duration(span) >= first
    assert span.start_timestamp
    assert span.end_timestamp
    assert duration(span) == span.end_timestamp - span.start_timestamp


@pytest.mark.usefixtures("sentry_env")
def test_initialize_secrets() -> None:
    with capture_sentry(initialize_sentry, release="1.0.0") as captured:
        make_failing_request()

    (error,) = captured.errors
    assert error["release"] == "1.0.0"
    assert error["fingerprint"] == ["{{ default }}", "some_env"]
    (span,) = [s for s in captured.spans if s["is_segment"]]
    for request in (error["request"], span):
        serialized = json.dumps(request)
        assert "secret-" not in serialized
        assert "192.0.2.1" not in serialized
        assert "harmless-query" in serialized

    # Secrets nested inside local variables can't be filtered by name, so no
    # local variables should be sent.
    frames = error["exception"]["values"][0]["stacktrace"]["frames"]
    assert frames[-1]["function"] == "fail"
    assert all("vars" not in f for f in frames)

    # Nothing else in the event should contain a secret either, apart from
    # the source code of this test in the context lines of its frames.
    for frame in frames:
        for key in ("pre_context", "context_line", "post_context"):
            frame.pop(key, None)
    assert "secret-" not in json.dumps(error)


@pytest.mark.usefixtures("sentry_env")
def test_initialize_data_collection() -> None:
    with capture_sentry(
        initialize_sentry,
        release="1.0.0",
        data_collection={"http_bodies": ["incoming_request"]},
    ) as captured:
        make_failing_request()

    # The overridden setting should change but the other defaults should not.
    (error,) = captured.errors
    assert error["request"]["data"] == {"password": "secret-body"}
    assert "cookies" not in error["request"]


@pytest.mark.usefixtures("sentry_env")
def test_initialize_logging() -> None:
    logger = logging.getLogger("safir.tests.sentry")
    with capture_sentry(initialize_sentry, release="1.0.0") as captured:
        logger.warning("some warning")
        logger.error("some error")
    (error,) = captured.errors
    assert error["logentry"]["message"] == "some error"


@pytest.mark.usefixtures("sentry_env")
def test_initialize_logging_override() -> None:
    with capture_sentry(
        initialize_sentry,
        release="1.0.0",
        integrations=[LoggingIntegration(level=None)],
    ) as captured:
        logging.getLogger("safir.tests.sentry").error("some error")
    assert captured.errors == []
