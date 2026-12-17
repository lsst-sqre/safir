"""Sentry configuration helpers."""

import logging
import os
from typing import Annotated, Any

import sentry_sdk
from pydantic import Field
from pydantic_settings import BaseSettings
from sentry_sdk.integrations.logging import LoggingIntegration

from safir.sentry._helpers import before_send_handler

__all__ = ["SentryConfig", "initialize_sentry", "should_enable_sentry"]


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
            description="Fraction of new traces to sample, between 0 and 1.",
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

    Safir limits automatic data collection and adds the standard library
    logging integration at the INFO breadcrumb and ERROR event levels by
    default. Override the collection policy with ``data_collection`` and
    logging behavior with ``integrations`` or ``disabled_integrations``.

    Parameters
    ----------
    release
        The version of this application that should be sent \
        with every Sentry event. For most Safir applications, you should pass \
        the value in ``<package>.__version__``.
    """
    if not should_enable_sentry():
        return

    # Approximate the SDK v2 defaults for send_default_pii=False.
    request_denylist = {
        "mode": "denylist",
        "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
    }
    additional_kwargs.setdefault(
        "data_collection",
        {
            "user_info": False,
            "http_bodies": [],
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "stack_frame_variables": {"mode": "denylist"},
            "http_headers": {"request": request_denylist},
            "cookies": request_denylist,
            "url_query_params": request_denylist,
        },
    )

    integrations = list(additional_kwargs.get("integrations") or ())
    disabled_integrations = (
        additional_kwargs.get("disabled_integrations") or ()
    )
    if (
        additional_kwargs.get("default_integrations", True)
        and not any(
            integration.identifier == LoggingIntegration.identifier
            for integration in integrations
        )
        and not any(
            integration is LoggingIntegration
            or isinstance(integration, LoggingIntegration)
            for integration in disabled_integrations
        )
    ):
        integrations.append(
            LoggingIntegration(
                breadcrumb_level=logging.INFO,
                event_level=logging.ERROR,
                level=None,
            )
        )
    additional_kwargs["integrations"] = integrations

    config = SentryConfig()
    kwargs = config.model_dump()
    sentry_sdk.init(
        before_send=before_send_handler,
        release=release,
        **kwargs,
        **additional_kwargs,
    )
