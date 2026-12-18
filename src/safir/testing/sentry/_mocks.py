"""Mocks for captured Sentry information and transport.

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

from dataclasses import dataclass, field
from typing import Any, override

from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

__all__ = [
    "Attachment",
    "CaptureTransport",
    "Captured",
]


@dataclass
class Attachment:
    """Contents and metadata of a Sentry attachment."""

    filename: str
    bytes: bytes
    content_type: str


@dataclass
class Captured:
    """A container for interesting items sent to Sentry.

    Logs, metrics, and spans are recorded as soon as they are created, rather
    than batched and sent from a background thread. Each value in their
    ``attributes`` is the bare value, without the type information that
    Sentry sends with it.
    """

    errors: list[dict[str, Any]] = field(default_factory=list)
    """Captured error events."""

    attachments: list[Attachment] = field(default_factory=list)
    """Captured attachments."""

    spans: list[dict[str, Any]] = field(default_factory=list)
    """Finished spans, in the order they finished."""

    logs: list[dict[str, Any]] = field(default_factory=list)
    """Captured Sentry logs."""

    metrics: list[dict[str, Any]] = field(default_factory=list)
    """Captured Sentry metrics."""


class CaptureTransport(Transport):
    """Sentry transport that stores errors and attachments.

    Parameters
    ----------
    captured
        Container in which to store them.
    """

    def __init__(self, captured: Captured) -> None:
        super().__init__()
        self._captured = captured

    @override
    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope:
            match item.headers.get("type"):
                case "event":
                    if item.payload.json is None:
                        raise ValueError("Sentry event has no JSON payload")
                    self._captured.errors.append(item.payload.json)
                case "attachment":
                    self._captured.attachments.append(
                        Attachment(
                            filename=item.headers["filename"],
                            bytes=item.payload.get_bytes(),
                            content_type=item.headers["content_type"],
                        )
                    )
                case _:
                    pass
