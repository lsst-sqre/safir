"""Sentry configuration helpers."""

import logging
import os
from typing import Annotated, Any

import sentry_sdk
from pydantic import Field
from pydantic_settings import BaseSettings
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.types import DataCollectionUserOptions

from safir.sentry._helpers import before_send_handler

__all__ = ["SentryConfig", "initialize_sentry", "should_enable_sentry"]

_PII_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]
"""Header, cookie, and query parameter terms filtered in addition to the
Sentry SDK's built-in denylist of sensitive terms.

These are the terms the Sentry SDK migration guide recommends to
approximate the behavior of ``send_default_pii=False`` in Sentry SDK 2.
"""

_STACK_FRAME_VARIABLE_TERMS = [
    "cookie",
    "x_forwarded_for",
    "x_real_ip",
    "ip_address",
    "remote_addr",
]
"""Local variable terms filtered in addition to the Sentry SDK's built-in
denylist of sensitive terms.

Sentry SDK 2 scrubbed these from local variables by default. The built-in
denylist covers the rest of the Sentry SDK 2 default denylist.
"""


def _default_data_collection() -> DataCollectionUserOptions:
    """Return the default Sentry ``data_collection`` option.

    This approximates the data collected by default by Sentry SDK 2, which is
    more conservative than the Sentry SDK 3 defaults.
    """
    return {
        "user_info": False,
        "http_bodies": [],
        "graphql": {"document": False, "variables": False},
        "gen_ai": {"inputs": False, "outputs": False},
        "mcp": {"inputs": False, "outputs": False},
        "database_query_data": False,
        "queues": False,
        "http_headers": {
            "request": {"mode": "denylist", "terms": list(_PII_TERMS)},
        },
        "cookies": {"mode": "denylist", "terms": list(_PII_TERMS)},
        "url_query_params": {"mode": "denylist", "terms": list(_PII_TERMS)},
        "stack_frame_variables": {
            "mode": "denylist",
            "terms": list(_STACK_FRAME_VARIABLE_TERMS),
        },
    }


class SentryConfig(BaseSettings):
    """Values from environment variables to configure Sentry.

    Most Safir apps should define at least these paramters when initializing
    Sentry. These are taken from enviroment variables and not part of the main
    app config class because we want to initialize Sentry before the app
    configuration is initialized.
    """

    dsn: Annotated[
        str,
        Field(
            validation_alias="SENTRY_DSN",
            description="DSN for sending events to Sentry",
        ),
    ]

    environment: Annotated[
        str,
        Field(
            validation_alias="SENTRY_ENVIRONMENT",
            description=(
                "Phalanx name of the Rubin Science Platform environment"
            ),
        ),
    ]

    traces_sample_rate: Annotated[
        float,
        Field(
            validation_alias="SENTRY_TRACES_SAMPLE_RATE",
            description=(
                "Fraction of traces to send to Sentry, expressed as a float "
                "between 0 and 1. 0 means send no traces, 1 means send every "
                "trace."
            ),
            ge=0,
            le=1,
        ),
    ] = 0


def should_enable_sentry() -> bool:
    """Return True if we should enable the Sentry integration."""
    return bool(os.environ.get("SENTRY_DSN"))


def initialize_sentry(release: str, **additional_kwargs: Any) -> None:
    """Initialize Sentry with env var values and the safir before_send handler.

    Most Safir apps should provide certain Sentry parameters. This method will
    validate and pass those parameters, as well as any additional parameters,
    to the Sentry SDK init function. It also adds
    `~safir.sentry.before_send_handler` so that
    `~safir.slack.blockkit.SlackException` values can be used.

    The Sentry SDK defaults are adjusted to approximate the behavior of
    Sentry SDK 2:

    - The ``data_collection`` option is set to collect roughly the same data
      as Sentry SDK 2 with ``send_default_pii=False``. Request bodies, user
      information, database query parameters, and queue message bodies are
      not sent, and sensitive local variables, headers, cookies, and query
      parameters are filtered. Keys passed in a ``data_collection`` parameter
      override the corresponding keys of this default.
    - Logged messages at error level or higher are sent to Sentry as events.
      Logged messages are not sent as Sentry logs. Pass a
      ``LoggingIntegration`` in the ``integrations`` parameter to change this.

    Parameters
    ----------
    release
        The version of this application that should be sent \
        with every Sentry event. For most Safir applications, you should pass \
        the value in ``<package>.__version__``.
    **additional_kwargs
        Additional parameters to pass to ``sentry_sdk.init``.
    """
    if not should_enable_sentry():
        return

    config = SentryConfig()
    kwargs = config.model_dump()

    data_collection = _default_data_collection()
    data_collection.update(additional_kwargs.pop("data_collection", {}))

    integrations = list(additional_kwargs.pop("integrations", []))
    if not any(isinstance(i, LoggingIntegration) for i in integrations):
        logging_integration = LoggingIntegration(
            level=None, event_level=logging.ERROR
        )
        integrations.append(logging_integration)

    sentry_sdk.init(
        before_send=before_send_handler,
        release=release,
        data_collection=data_collection,
        integrations=integrations,
        **kwargs,
        **additional_kwargs,
    )
