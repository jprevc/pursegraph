from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import sentry_sdk
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from pursegraph import error_reporting

if TYPE_CHECKING:
    from sentry_sdk._types import Event

pytestmark = pytest.mark.django_db


class FakeTransport(Transport):
    def __init__(self, options: dict[str, object] | None = None) -> None:
        super().__init__(options)
        self.events: list[Event] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event:
            self.events.append(event)


@pytest.fixture
def events() -> Iterator[list[Event]]:
    transport = FakeTransport()
    error_reporting.init(
        "https://key@glitchtip.invalid/1",
        "test",
        None,
        transport=transport,
        default_integrations=False,
    )
    yield transport.events
    sentry_sdk.get_client().close()
    sentry_sdk.init()  # back to the disabled client


def test_the_sdk_is_not_initialised_without_a_dsn() -> None:
    assert settings.SENTRY_DSN == ""
    assert not sentry_sdk.get_client().is_active()


def test_before_send_strips_what_a_request_and_user_carry() -> None:
    event = {
        "request": {
            "url": "http://x/import/",
            "method": "POST",
            "data": {"file": "secret"},
            "cookies": {"sessionid": "abc"},
            "query_string": "iban=SI56",
            "headers": {"Cookie": "abc"},
        },
        "exception": {"values": [{"type": "ValueError", "value": "bad '12,50 Mercator'"}]},
        "user": {"id": "3", "email": "a@b.c", "username": "ana", "ip_address": "1.2.3.4"},
    }

    stripped = error_reporting.strip_household_data(event, {})

    assert stripped["request"] == {"url": "http://x/import/", "method": "POST"}
    assert stripped["user"] == {"id": "3"}
    assert stripped["exception"]["values"] == [{"type": "ValueError", "value": ""}]


def test_a_parse_error_during_import_is_one_event_without_statement_content(
    logged_in_client: Client, events: list[Event]
) -> None:
    content = Path(__file__).parent.joinpath("fixtures", "revolut.csv").read_bytes()
    header, first, *rest = content.decode().splitlines()
    broken = "\n".join([header, first.replace("EUR", "XYZ", 1) + ",SI56000000000000000", *rest])
    name = "ana-secret-statement.csv"

    logged_in_client.post(
        "/import/",
        {
            "file": SimpleUploadedFile(name, broken.encode()),
            "account": "new",
            "new_account_name": "Ana",
        },
    )

    errors = [event for event in events if event.get("level") == "error"]
    assert len(errors) == 1
    event = errors[0]
    assert event["fingerprint"] == ["parse-error", "revolut_csv", "unsupported row"]
    assert (
        event["logentry"]["formatted"] == "Statement parse failed in revolut_csv: unsupported row"
    )
    assert "exception" not in event
    everything = json.dumps(event)
    for secret in (name, "SI56000000000000000", "XYZ", first.split(",")[0]):
        assert secret not in everything
    assert event.get("request") in (None, {}) or set(event["request"]) <= {"url", "method"}
    assert "extra" not in event or not event["extra"].get("row")
