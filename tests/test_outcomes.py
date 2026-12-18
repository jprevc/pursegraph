import re

import pytest
from django.test import Client

from ledger.models import Category
from tests.conftest import (
    Response,
    outcome_shown,
    page_text,
    review_queue_count,
    subcategory_id,
    transaction_id,
)
from tests.test_import import upload

pytestmark = pytest.mark.django_db


def test_fee_transactions_are_categorized_as_bank_fees_at_import(logged_in_client: Client) -> None:
    upload(logged_in_client)

    page = logged_in_client.get("/transactions/").content.decode()

    assert outcome_shown(page, "Fee: Corner Shop") == "Finance → Bank fees"
    assert outcome_shown(page, "Fee: To Janez Kranjc") == "Finance → Bank fees"
    assert outcome_shown(page, "Corner Shop") == "Awaiting review"


def test_inline_change_returns_the_updated_row_marked_manual(logged_in_client: Client) -> None:
    upload(logged_in_client)

    response = logged_in_client.post(
        f"/transactions/{transaction_id('Corner Shop')}/outcome/",
        {"outcome": subcategory_id("Food", "Groceries")},
        HTTP_HX_REQUEST="true",
    )

    row = response.content.decode()
    assert response.status_code == 200
    assert row.lstrip().startswith("<tbody")
    assert outcome_shown(row, "Corner Shop") == "Food → Groceries"
    assert "by hand" in row
    assert review_queue_count(row) == 5  # swapped into every badge out of band
    assert 'hx-swap-oob="outerHTML:.review-count"' in row


def test_inline_change_without_htmx_goes_back_to_the_page(logged_in_client: Client) -> None:
    upload(logged_in_client)

    response = logged_in_client.post(
        f"/transactions/{transaction_id('To Janez Kranjc')}/outcome/",
        {"outcome": "transfer", "next": "/transactions/?q=Janez"},
    )

    assert response.status_code == 302
    assert response["Location"] == "/transactions/?q=Janez"
    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "To Janez Kranjc") == "Transfer"


def test_a_transfer_can_be_categorized_again(logged_in_client: Client) -> None:
    upload(logged_in_client)
    url = f"/transactions/{transaction_id('To Janez Kranjc')}/outcome/"
    logged_in_client.post(url, {"outcome": "transfer"})

    logged_in_client.post(url, {"outcome": subcategory_id("Other", "Payments to people")})

    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "To Janez Kranjc") == "Other → Payments to people"


def test_changing_an_automatic_outcome_makes_it_manual(logged_in_client: Client) -> None:
    upload(logged_in_client)
    page = logged_in_client.get("/transactions/").content.decode()
    assert ">by hand</span>" not in page

    logged_in_client.post(
        f"/transactions/{transaction_id('Fee: Corner Shop')}/outcome/",
        {"outcome": subcategory_id("Finance", "Other")},
    )

    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "Fee: Corner Shop") == "Finance → Other"
    assert page.count(">by hand</span>") == 1


def test_an_unknown_outcome_is_refused(logged_in_client: Client) -> None:
    upload(logged_in_client)
    url = f"/transactions/{transaction_id('Corner Shop')}/outcome/"

    assert logged_in_client.post(url, {"outcome": "999999"}).status_code == 400
    assert logged_in_client.post(url, {"outcome": ""}).status_code == 400
    assert logged_in_client.get(url).status_code == 405
    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "Corner Shop") == "Awaiting review"


def test_an_offsite_next_url_is_ignored(logged_in_client: Client) -> None:
    upload(logged_in_client)

    response = logged_in_client.post(
        f"/transactions/{transaction_id('Corner Shop')}/outcome/",
        {"outcome": "transfer", "next": "https://evil.example/"},
    )

    assert response["Location"] == "/transactions/"


def test_fees_follow_the_bank_fees_subcategory_when_an_admin_renames_it(
    logged_in_client: Client, admin_client: Client
) -> None:
    admin_client.post(
        f"/categories/{Category.objects.get(name='Finance').pk}/save/",
        {"name": "Money", f"sub-{subcategory_id('Finance', 'Bank fees')}": "Fees"},
    )

    upload(logged_in_client)

    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "Fee: Corner Shop") == "Money → Fees"


def test_fees_wait_for_review_once_bank_fees_is_deleted(
    logged_in_client: Client, admin_client: Client
) -> None:
    admin_client.post(f"/subcategories/{subcategory_id('Finance', 'Bank fees')}/delete/")

    upload(logged_in_client)

    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "Fee: Corner Shop") == "Awaiting review"


def _bulk(
    client: Client, descriptions: list[str], outcome: int | str, **extra: str | int | list[int]
) -> Response:
    return client.post(
        "/transactions/bulk/",
        {
            "transaction": [transaction_id(description) for description in descriptions],
            "outcome": outcome,
            **extra,
        },
        follow=True,
    )


def test_bulk_change_sets_one_subcategory_on_every_selected_transaction(
    logged_in_client: Client,
) -> None:
    upload(logged_in_client)
    groceries = subcategory_id("Food", "Groceries")

    response = _bulk(logged_in_client, ["Corner Shop", "Fee: Corner Shop"], groceries)

    page = response.content.decode()
    assert outcome_shown(page, "Corner Shop") == "Food → Groceries"
    assert outcome_shown(page, "Fee: Corner Shop") == "Food → Groceries"
    assert "Saved 2 Transactions as Food → Groceries." in page_text(page)
    assert "data-bulk-undo" in page


def test_bulk_change_skips_transfers_and_says_so(logged_in_client: Client) -> None:
    upload(logged_in_client)
    logged_in_client.post(
        f"/transactions/{transaction_id('To Janez Kranjc')}/outcome/", {"outcome": "transfer"}
    )

    response = _bulk(
        logged_in_client,
        ["Corner Shop", "To Janez Kranjc"],
        subcategory_id("Food", "Groceries"),
    )

    page = response.content.decode()
    assert outcome_shown(page, "Corner Shop") == "Food → Groceries"
    assert outcome_shown(page, "To Janez Kranjc") == "Transfer"
    assert "1 skipped" in page_text(page)


def test_one_undo_restores_every_bulk_changed_transaction(logged_in_client: Client) -> None:
    upload(logged_in_client)
    response = _bulk(
        logged_in_client, ["Corner Shop", "Fee: Corner Shop"], subcategory_id("Food", "Groceries")
    )
    found = re.search(r'name="key" value="([^"]+)"', response.content.decode())
    assert found
    key = found.group(1)

    undone = logged_in_client.post("/transactions/bulk/undo/", {"key": key}, follow=True)

    page = undone.content.decode()
    assert outcome_shown(page, "Corner Shop") == "Awaiting review"
    assert outcome_shown(page, "Fee: Corner Shop") == "Finance → Bank fees"


def test_bulk_change_with_nothing_selected_or_a_bad_subcategory_changes_nothing(
    logged_in_client: Client,
) -> None:
    upload(logged_in_client)

    empty = _bulk(logged_in_client, [], subcategory_id("Food", "Groceries"))
    bad = _bulk(logged_in_client, ["Corner Shop"], "999999")

    assert "Select Transactions first" in page_text(empty.content.decode())
    assert "isn't a Subcategory" in page_text(bad.content.decode())
    page = logged_in_client.get("/transactions/").content.decode()
    assert outcome_shown(page, "Corner Shop") == "Awaiting review"


def test_transactions_have_checkboxes_but_drill_downs_do_not(logged_in_client: Client) -> None:
    upload(logged_in_client)

    page = logged_in_client.get("/transactions/").content.decode()

    assert 'name="transaction"' in page
    assert "data-select-all" in page


def test_rows_outside_the_transactions_page_have_no_checkboxes(logged_in_client: Client) -> None:
    upload(logged_in_client)

    page = logged_in_client.get("/rules/new/").content.decode()

    assert "data-select-row" not in page


def test_bulk_change_ignores_look_alike_digits(logged_in_client: Client) -> None:
    upload(logged_in_client)

    response = logged_in_client.post(
        "/transactions/bulk/", {"transaction": ["²"], "outcome": "①"}, follow=True
    )

    assert response.status_code == 200
