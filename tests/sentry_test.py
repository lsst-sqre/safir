"""Tests for Sentry helpers."""

import logging
from collections.abc import Callable, Generator
from datetime import timedelta
from typing import Any, override
from unittest.mock import ANY, Mock

import pytest
import sentry_sdk
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.traces import NoOpSpan

from safir.sentry import duration, initialize_sentry
from safir.sentry._helpers import report_exception
from safir.slack.blockkit import SentryEventInfo, SlackException
from safir.slack.webhook import SlackIgnoredException, SlackWebhookClient
from safir.testing.sentry import (
    Captured,
    capture_events_fixture,
    sentry_init_fixture,
)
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


@pytest.fixture
def initialize_test_sentry(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[Callable[..., Captured]]:
    """Use the application initializer with an isolated test transport."""
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "test_env")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.25")
    with sentry_init_fixture() as init:
        monkeypatch.setattr(sentry_sdk, "init", init)

        def initialize(**options: Any) -> Captured:
            initialize_sentry("test-release", **options)
            return capture_events_fixture(monkeypatch)()

        yield initialize


@pytest.mark.parametrize("dsn", [None, ""])
def test_initialize_sentry_without_dsn(
    dsn: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if dsn is None:
        monkeypatch.delenv("SENTRY_DSN", raising=False)
    else:
        monkeypatch.setenv("SENTRY_DSN", dsn)
    monkeypatch.delenv("SENTRY_ENVIRONMENT", raising=False)
    init = Mock()
    monkeypatch.setattr(sentry_sdk, "init", init)
    initialize_sentry("test-release")
    init.assert_not_called()


def test_initialize_sentry_fastapi(
    initialize_test_sentry: Callable[..., Captured],
) -> None:
    app = FastAPI()

    @app.post("/fail")
    async def fail(request: Request) -> None:
        body = await request.json()
        password = body["password"]
        assert password
        raise SomeError("hoo", "baz", "someuser")

    captured = initialize_test_sentry()
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/fail", json={"password": "sensitive"})
    assert response.status_code == 500
    assert sentry_sdk.get_client().options["traces_sample_rate"] == 0.25

    (error,) = captured.errors
    assert error["fingerprint"] == ["{{ default }}", "test_env"]
    assert error["release"] == "test-release"
    assert error["user"]["username"] == "someuser"
    assert error["tags"]["woo"] == "hoo"
    assert error["contexts"]["foo"] == {"bar": "baz"}
    assert not error["request"].get("data")
    frames = error["exception"]["values"][-1]["stacktrace"]["frames"]
    frame = next(frame for frame in frames if frame["function"] == "fail")
    assert "sensitive" not in frame["vars"]["password"]


@pytest.mark.parametrize(
    ("options", "expected_messages"),
    [
        ({}, ["error message", "critical message"]),
        ({"default_integrations": False}, []),
        ({"disabled_integrations": [LoggingIntegration]}, []),
        (
            {
                "integrations": [
                    LoggingIntegration(event_level=logging.CRITICAL)
                ]
            },
            ["critical message"],
        ),
    ],
    ids=["default", "disable-defaults", "disable-logging", "custom"],
)
def test_initialize_sentry_logging(
    options: dict[str, Any],
    expected_messages: list[str],
    initialize_test_sentry: Callable[..., Captured],
) -> None:
    captured = initialize_test_sentry(**options)
    logger = logging.getLogger("safir.sentry.test")
    logger.error("error message")
    logger.critical("critical message")
    assert [e["logentry"]["message"] for e in captured.errors] == (
        expected_messages
    )


def test_initialize_sentry_custom_data_collection(
    initialize_test_sentry: Callable[..., Captured],
) -> None:
    initialize_test_sentry(data_collection={"stack_frame_variables": False})
    options = sentry_sdk.get_client().options["data_collection"]
    assert options["stack_frame_variables"] is False
    assert options["user_info"] is True


def test_env_fingerprint_before_send(
    sentry_fingerprint_items: Captured,
) -> None:
    sentry_sdk.capture_exception(Exception("some error"))
    (error,) = sentry_fingerprint_items.errors
    assert error["fingerprint"] == ["{{ default }}", "some_env"]


def test_span_duration(sentry_combo_items: Captured) -> None:
    span = sentry_sdk.start_span(name="duration-test")
    start = span.start_timestamp
    assert start is not None
    assert duration(span) >= timedelta()
    span.end(end_timestamp=start + timedelta(seconds=2))
    assert duration(span) == timedelta(seconds=2)
    assert duration(NoOpSpan()) == timedelta()


def test_capture_spans(sentry_combo_items: Captured) -> None:
    with pytest.raises(TimeoutError, match="0/1 captured"):
        sentry_combo_items.wait_for_spans(1, timeout=0)

    with sentry_sdk.start_span(name="parent"):
        with sentry_sdk.start_span(name="child") as span:
            span.set_attribute("test.count", 42)
    sentry_sdk.flush()

    captured_spans = sentry_combo_items.wait_for_spans(2)
    spans = {span["name"]: span for span in captured_spans}
    assert set(spans) == {"parent", "child"}
    assert spans["child"]["trace_id"] == spans["parent"]["trace_id"]
    assert spans["child"]["parent_span_id"] == spans["parent"]["span_id"]
    assert spans["child"]["attributes"]["test.count"]["value"] == 42


def test_sentry_fixture_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    global_scope = sentry_sdk.get_global_scope()
    client = global_scope.client
    isolation_scope = sentry_sdk.get_isolation_scope()
    current_scope = sentry_sdk.get_current_scope()
    events = capture_events_fixture(monkeypatch)

    with sentry_init_fixture() as init_outer:
        init_outer(environment="outer")
        outer_client = sentry_sdk.get_client()
        outer_events = events()
        sentry_sdk.get_global_scope().set_tag("global", "outer")
        sentry_sdk.get_current_scope().set_tag("current", "outer")
        sentry_sdk.set_tag("isolation", "outer")
        sentry_sdk.add_attachment(bytes=b"outer", filename="outer.txt")

        with (
            pytest.raises(RuntimeError, match="test failure"),
            sentry_init_fixture() as init_inner,
        ):
            init_inner(environment="inner")
            inner_client = sentry_sdk.get_client()
            inner_events = events()
            sentry_sdk.set_tag("isolation", "inner")
            sentry_sdk.capture_exception(ValueError("inner"))
            raise RuntimeError("test failure")

        assert inner_client.transport is None
        assert sentry_sdk.get_client() is outer_client
        sentry_sdk.capture_exception(ValueError("outer"))

    assert outer_client.transport is None
    assert sentry_sdk.get_global_scope() is global_scope
    assert global_scope.client is client
    assert sentry_sdk.get_isolation_scope() is isolation_scope
    assert sentry_sdk.get_current_scope() is current_scope
    (inner_error,) = inner_events.errors
    assert inner_error["environment"] == "inner"
    assert inner_error["tags"] == {"isolation": "inner"}
    assert inner_events.attachments == []
    (outer_error,) = outer_events.errors
    assert outer_error["environment"] == "outer"
    assert outer_error["tags"] == dict.fromkeys(
        ("global", "current", "isolation"), "outer"
    )
    (outer_attachment,) = outer_events.attachments
    assert outer_attachment.filename == "outer.txt"
    assert outer_attachment.bytes == b"outer"
    assert outer_attachment.content_type == "text/plain"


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
