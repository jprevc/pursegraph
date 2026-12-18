"""Error reporting to a Sentry-compatible server (GlitchTip), on only when SENTRY_DSN is set.

A Household's financial data must never leave in an event, so the SDK is set to send none of it and
`strip_household_data` removes what could still slip in.
"""

import logging
from typing import Any

import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

REQUEST_KEYS_KEPT = {"url", "method"}


def strip_household_data(event: Any, hint: Any) -> Any:
    """`before_send`: leave the request its URL and method, the user its id, and an exception its
    type: an exception's message can quote a Statement's row."""
    for exception in event.get("exception", {}).get("values", []):
        exception["value"] = ""
    request = event.get("request")
    if request:
        event["request"] = {
            key: value for key, value in request.items() if key in REQUEST_KEYS_KEPT
        }
    user = event.get("user")
    if user:
        event["user"] = {"id": user["id"]} if "id" in user else {}
    return event


def init(dsn: str, environment: str, release: str | None, **options: Any) -> None:
    """Starts error reporting to the DSN, sending no personal data and stripping Household data from events.

    :param options: further options for the Sentry SDK.
    """
    sentry_sdk.init(
        dsn=dsn,
        environment=environment,
        release=release,
        send_default_pii=False,
        include_local_variables=False,
        max_request_body_size="never",
        traces_sample_rate=0,
        integrations=[
            DjangoIntegration(),
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        before_send=strip_household_data,
        **options,
    )
