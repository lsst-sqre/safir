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

from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from typing import Any

import sentry_sdk

from ._mocks import Captured, CaptureTransport

__all__ = ["capture_sentry"]


@contextmanager
def capture_sentry(
    init: Callable[..., Any] = sentry_sdk.init, **options: Any
) -> Generator[Captured]:
    """Initialize Sentry and capture everything that would be sent to it.

    Nothing is sent over the network. The previous Sentry client is restored
    when the context manager exits.

    Parameters
    ----------
    init
        Function that initializes Sentry. It must pass any keyword arguments
        it doesn't recognize to ``sentry_sdk.init``, as
        `~safir.sentry.initialize_sentry` does.
    **options
        Arguments to pass to ``init``. Backpressure handling and session
        tracking are turned off by default, since they run in background
        threads.

    Yields
    ------
    Captured
        Container for the captured items.

    Raises
    ------
    RuntimeError
        Raised if ``init`` did not initialize Sentry. For
        `~safir.sentry.initialize_sentry`, this normally means that the
        ``SENTRY_DSN`` environment variable is not set.
    """
    captured = Captured()
    transport = CaptureTransport(captured)
    options.setdefault("enable_backpressure_handling", False)
    options.setdefault("auto_session_tracking", False)

    scope = sentry_sdk.get_global_scope()
    old_client = scope.client
    try:
        init(transport=transport, **options)
        client = sentry_sdk.get_client()
        if client.transport is not transport:
            raise RuntimeError("Sentry was not initialized")

        # Sentry normally batches these and sends them from background
        # threads. Record them synchronously instead.
        for name, items in (
            ("log_batcher", captured.logs),
            ("metrics_batcher", captured.metrics),
            ("span_batcher", captured.spans),
        ):
            setattr(client, name, _Recorder(items))

        yield captured
    finally:
        scope.set_client(old_client)


class _Recorder:
    """Replacement for a Sentry batcher that records each item it is given.

    Sentry adds logs, metrics, and spans to a batcher, which sends them from a
    background thread. This records them immediately instead.

    Parameters
    ----------
    items
        List to which to append each item.
    """

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def add(self, item: Mapping[str, Any]) -> None:
        """Record an item, without the SDK's internal keys."""
        self._items.append(
            {k: v for k, v in item.items() if not k.startswith("_")}
        )

    def flush(self) -> None:
        """Do nothing, since items are recorded when they are added."""

    def kill(self) -> None:
        """Do nothing, since there is no background thread to stop."""
