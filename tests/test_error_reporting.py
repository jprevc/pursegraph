import json
from pathlib import Path

import pytest
import sentry_sdk
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from sentry_sdk.transport import Transport

from pursegraph import error_reporting

pytestmark = pytest.mark.django_db


class FakeTransport(Transport):
    def __init__(self, options=None):
        super().__init__(options)
        self.events = []

    def capture_envelope(self, envelope):
        if envelope.get_event():
            self.events.append(envelope.get_event())


@pytest.fixture
def events():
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


def test_the_sdk_is_not_initialised_without_a_dsn():
    assert settings.SENTRY_DSN == ""
    assert not sentry_sdk.get_client().is_active()


def test_before_send_strips_what_a_request_and_user_carry():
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
    logged_in_client, events
):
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

    errors = [e for e in events if e.get("level") == "error"]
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
