"""Fixtures for captured Sentry information and transport.

Taken from the `Sentry Python SDK's unit tests
<https://github.com/getsentry/sentry-python/blob/3.1.0/tests/conftest.py>`__.
"""

# Copyright (c) 2018 Functional Software, Inc. dba Sentry
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to
# deal in the Software without restriction, including without limitation the
# rights to use, copy, modify, merge, publish, distribute, sublicense, and/or
# sell copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
# FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS
# IN THE SOFTWARE.

import contextlib
import threading
from collections.abc import Callable, Generator
from typing import Any, override

import pytest
import sentry_sdk
from sentry_sdk._batcher import Batcher
from sentry_sdk._log_batcher import LogBatcher
from sentry_sdk._metrics_batcher import MetricsBatcher
from sentry_sdk._span_batcher import SpanBatcher
from sentry_sdk.envelope import Envelope

from ._mocks import Attachment, Captured, TestTransport

__all__ = [
    "capture_events_fixture",
    "sentry_init_fixture",
]

_sending = threading.local()
"""Whether the current thread is sending an item from a batcher.

Used to prevent recursion if sending an item causes another item to be
added, such as a log message generated while sending a log.
"""


def _send_synchronously(batcher: Batcher[Any], item: Any) -> None:
    """Immediately send a single item from a batcher in its own envelope."""
    if getattr(_sending, "active", False):
        return
    _sending.active = True
    try:
        envelope = Envelope()
        envelope.add_item(batcher._to_envelope_item([item]))  # noqa: SLF001
        batcher._capture_func(envelope)  # noqa: SLF001
    finally:
        _sending.active = False


class _SynchronousLogBatcher(LogBatcher):
    """Log batcher that sends each log immediately."""

    @override
    def add(self, item: Any) -> None:
        _send_synchronously(self, item)


class _SynchronousMetricsBatcher(MetricsBatcher):
    """Metrics batcher that sends each metric immediately."""

    @override
    def add(self, item: Any) -> None:
        _send_synchronously(self, item)


class _SynchronousSpanBatcher(SpanBatcher):
    """Span batcher that sends each span as soon as it finishes."""

    @override
    def add(self, span: Any) -> None:
        _send_synchronously(self, span)


def _install_synchronous_batchers(client: sentry_sdk.Client) -> None:
    """Replace the batchers of a Sentry client with synchronous versions.

    The Sentry SDK batches spans, logs, and metrics and sends them from
    background threads. Replace those batchers with versions that send each
    item immediately in the thread that created it, so that tests can check
    captured items without waiting for a background thread and no background
    threads are started.

    This relies on private internals of the Sentry SDK, so it should be
    checked whenever the Sentry SDK is upgraded.
    """

    def capture_envelope(envelope: Envelope) -> None:
        # Look up the transport each time so that changes made by
        # capture_events_fixture take effect.
        if client.transport:
            client.transport.capture_envelope(envelope)

    def record_lost_event(*args: Any, **kwargs: Any) -> None:
        if client.transport:
            client.transport.record_lost_event(*args, **kwargs)

    client.log_batcher = _SynchronousLogBatcher(
        capture_func=capture_envelope, record_lost_func=record_lost_event
    )
    client.metrics_batcher = _SynchronousMetricsBatcher(
        capture_func=capture_envelope, record_lost_func=record_lost_event
    )
    client.span_batcher = _SynchronousSpanBatcher(
        capture_func=capture_envelope, record_lost_func=record_lost_event
    )


@contextlib.contextmanager
def sentry_init_fixture() -> Generator[Callable[..., None]]:
    """Return an init function that initializes Sentry for tests.

    The init function takes the same arguments as ``sentry_sdk.init``. It
    injects a no-op transport and configures the Sentry client to not start
    any background threads, so that everything sent to Sentry is passed to
    the transport immediately. Backpressure handling and automatic session
    tracking are disabled by default for this reason.

    Any clients created by the init function are closed when the context
    manager exits, and the previous client is restored.
    """
    clients: list[sentry_sdk.Client] = []

    def inner(*a: Any, **kw: Any) -> None:
        kw.setdefault("transport", TestTransport())
        kw.setdefault("enable_backpressure_handling", False)
        kw.setdefault("auto_session_tracking", False)
        client = sentry_sdk.Client(*a, **kw)
        _install_synchronous_batchers(client)
        clients.append(client)
        sentry_sdk.get_global_scope().set_client(client)

    old_client = sentry_sdk.get_global_scope().client
    try:
        sentry_sdk.get_current_scope().set_client(None)
        yield inner
    finally:
        sentry_sdk.get_global_scope().set_client(old_client)
        for client in clients:
            client.close()


def _unwrap_spans(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert a span envelope item payload to a list of spans."""
    spans = []
    for item in payload["items"]:
        span = {k: v for k, v in item.items() if k != "attributes"}
        span["attributes"] = {
            k: v["value"] for k, v in item.get("attributes", {}).items()
        }
        spans.append(span)
    return spans


def capture_events_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], Captured]:
    """Return a function that returns a container with items sent to Sentry."""

    def inner() -> Captured:
        test_client = sentry_sdk.get_client()
        if test_client.transport is None:
            msg = "Error patching Sentry transport: client.transport is None"
            raise RuntimeError(msg)
        old_capture_envelope = test_client.transport.capture_envelope

        captured = Captured(errors=[], spans=[], attachments=[])

        def append(envelope: Envelope) -> None:
            for item in envelope:
                match item.headers.get("type"):
                    case "event":
                        if item.payload.json is None:
                            raise ValueError(
                                "Sentry event unexpectedly missing json"
                                " payload"
                            )
                        captured.errors.append(item.payload.json)
                    case "span":
                        if item.payload.json is None:
                            raise ValueError(
                                "Sentry span unexpectedly missing json payload"
                            )
                        spans = _unwrap_spans(item.payload.json)
                        captured.spans.extend(spans)
                    case "attachment":
                        captured.attachments.append(
                            Attachment(
                                filename=item.headers["filename"],
                                bytes=item.payload.get_bytes(),
                                content_type=item.headers["content_type"],
                            )
                        )
                    case _:
                        pass
            return old_capture_envelope(envelope)

        monkeypatch.setattr(test_client.transport, "capture_envelope", append)

        return captured

    return inner
