"""Sentry configuration helpers."""

import logging
import os
from collections.abc import Iterable
from typing import Annotated, Any

import sentry_sdk
from pydantic import Field
from pydantic_settings import BaseSettings
from sentry_sdk.integrations import Integration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.types import DataCollectionUserOptions

from safir.sentry._helpers import before_send_handler

__all__ = ["SentryConfig", "initialize_sentry", "should_enable_sentry"]

_IDENTIFYING_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]
"""Extra terms that mark headers and query parameters as identifying users."""

_DEFAULT_DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {
        "request": {
            "mode": "denylist",
            "terms": [*_IDENTIFYING_TERMS, "cookie"],
        }
    },
    "http_bodies": [],
    "url_query_params": {"mode": "denylist", "terms": _IDENTIFYING_TERMS},
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}
"""Default restrictions on the data that Sentry collects.

The defaults in the Sentry SDK send request bodies, cookies, and the values of
local variables without filtering out secrets. The terms are added to the
SDK's own list of sensitive terms, and match any part of a name.

Local variables are not collected at all, since filtering only checks their
names. Secrets nested inside them would still be sent, such as the database
password in the connection parameters in asyncpg stack frames.
"""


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

    Two defaults differ from those of the Sentry SDK:

    * Data that may contain secrets or identify users, such as cookies,
      request bodies, and the values of local variables in stack traces, is
      not collected.
    * Messages logged at the error level or higher create Sentry events.

    Parameters
    ----------
    release
        The version of this application that should be sent \
        with every Sentry event. For most Safir applications, you should pass \
        the value in ``<package>.__version__``.
    **additional_kwargs
        Additional arguments to pass to ``sentry_sdk.init``. Any top-level \
        keys in ``data_collection`` replace the corresponding Safir defaults, \
        and the rest of the defaults still apply. If ``integrations`` \
        contains a ``LoggingIntegration``, it is used instead of the Safir \
        default.
    """
    if not should_enable_sentry():
        return

    config = SentryConfig()
    kwargs = config.model_dump()
    data_collection: DataCollectionUserOptions = {
        **_DEFAULT_DATA_COLLECTION,
        **(additional_kwargs.pop("data_collection", None) or {}),
    }
    integrations = _add_logging_integration(
        additional_kwargs.pop("integrations", None) or []
    )
    sentry_sdk.init(
        before_send=before_send_handler,
        data_collection=data_collection,
        integrations=integrations,
        release=release,
        **kwargs,
        **additional_kwargs,
    )


def _add_logging_integration(
    integrations: Iterable[Integration],
) -> list[Integration]:
    """Add the default logging integration unless one was provided.

    The Sentry SDK does not enable this integration itself, and by default it
    sends Sentry logs instead of creating events.
    """
    result = list(integrations)
    if not any(isinstance(i, LoggingIntegration) for i in result):
        result.append(
            LoggingIntegration(level=None, event_level=logging.ERROR)
        )
    return result
