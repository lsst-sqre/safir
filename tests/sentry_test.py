"""Tests for Sentry helpers."""

import logging
import threading
from collections.abc import Generator
from datetime import timedelta
from typing import override
from unittest.mock import ANY

import pytest
import sentry_sdk
import structlog
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.logging import LoggingIntegration

from safir.sentry import duration, initialize_sentry, report_exception
from safir.slack.blockkit import SentryEventInfo, SlackException
from safir.slack.webhook import SlackIgnoredException, SlackWebhookClient
from safir.testing.sentry import (
    Captured,
    TestTransport,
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


def test_duration(sentry_combo_items: Captured) -> None:
    with sentry_sdk.start_span(name="test") as span:
        assert duration(span) >= timedelta(seconds=0)
    finished = duration(span)
    assert finished > timedelta(seconds=0)
    assert duration(span) == finished


@pytest.fixture
def sentry_env(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """Set the Sentry environment variables and restore the Sentry client."""
    monkeypatch.setenv("SENTRY_DSN", "https://public@sentry.example.com/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "some_env")
    with sentry_init_fixture():
        yield
        sentry_sdk.get_client().close()


def _capture_item_types(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the type of every envelope item sent to Sentry."""
    transport = sentry_sdk.get_client().transport
    assert transport
    old_capture_envelope = transport.capture_envelope
    types: list[str] = []

    def capture_envelope(envelope: Envelope) -> None:
        types.extend(str(item.type) for item in envelope)
        old_capture_envelope(envelope)

    monkeypatch.setattr(transport, "capture_envelope", capture_envelope)
    return types


def _raise_with_locals() -> None:
    token = "some-token"
    remote_addr = "192.0.2.1"
    harmless = "ok"
    raise ValueError(f"{token} {remote_addr} {harmless}")


@pytest.mark.usefixtures("sentry_env")
def test_initialize_sentry_data_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initialize_sentry(release="1.0.0", transport=TestTransport())
    captured = capture_events_fixture(monkeypatch)()

    options = sentry_sdk.get_client().options
    assert options["release"] == "1.0.0"
    assert options["environment"] == "some_env"
    data_collection = options["data_collection"]
    assert data_collection["user_info"] is False
    assert data_collection["http_bodies"] == []
    assert data_collection["database_query_data"] is False

    try:
        _raise_with_locals()
    except ValueError as e:
        sentry_sdk.capture_exception(e)

    (error,) = captured.errors
    frame = error["exception"]["values"][0]["stacktrace"]["frames"][-1]
    assert frame["vars"] == {
        "token": "'[Filtered]'",
        "remote_addr": "'[Filtered]'",
        "harmless": "'ok'",
    }


@pytest.mark.usefixtures("sentry_env")
def test_initialize_sentry_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    initialize_sentry(release="1.0.0", transport=TestTransport())
    captured = capture_events_fixture(monkeypatch)()
    item_types = _capture_item_types(monkeypatch)

    logger = logging.getLogger(__name__)
    logger.warning("Some warning")
    logger.error("Some error")
    sentry_sdk.flush()

    (error,) = captured.errors
    assert error["logentry"]["formatted"] == "Some error"
    assert item_types == ["event"]


@pytest.mark.usefixtures("sentry_env")
def test_initialize_sentry_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    initialize_sentry(
        release="1.0.0",
        transport=TestTransport(),
        data_collection={"stack_frame_variables": False},
        integrations=[LoggingIntegration(level=None, event_level=None)],
    )
    captured = capture_events_fixture(monkeypatch)()

    data_collection = sentry_sdk.get_client().options["data_collection"]
    assert data_collection["stack_frame_variables"] is False
    assert data_collection["user_info"] is False

    logging.getLogger(__name__).error("Some error")
    assert captured.errors == []

    try:
        _raise_with_locals()
    except ValueError as e:
        sentry_sdk.capture_exception(e)

    (error,) = captured.errors
    frame = error["exception"]["values"][0]["stacktrace"]["frames"][-1]
    assert "vars" not in frame


def test_capture_spans(sentry_combo_items: Captured) -> None:
    with sentry_sdk.start_span(
        name="outer", attributes={"sentry.op": "test.outer"}
    ):
        with sentry_sdk.start_span(
            name="inner", attributes={"sentry.op": "test.inner", "foo": "bar"}
        ):
            pass
        assert [s["name"] for s in sentry_combo_items.spans] == ["inner"]

    inner, outer = sentry_combo_items.spans
    assert outer["name"] == "outer"
    assert outer["is_segment"]
    assert outer["attributes"]["sentry.op"] == "test.outer"
    assert inner["parent_span_id"] == outer["span_id"]
    assert inner["attributes"]["sentry.op"] == "test.inner"
    assert inner["attributes"]["foo"] == "bar"


@pytest.mark.usefixtures("sentry_combo_items")
def test_no_background_threads() -> None:
    before = set(threading.enumerate())

    with sentry_sdk.start_span(name="span"):
        sentry_sdk.logger.info("Some log message")
        sentry_sdk.metrics.count("some.metric", 1)
        sentry_sdk.capture_exception(ValueError("Some error"))

    assert set(threading.enumerate()) - before == set()
