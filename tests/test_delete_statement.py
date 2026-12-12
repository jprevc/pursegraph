"""Deleting a Statement: only its own Transactions go, and the Coverage shrinks. It confirms inline on the board it
was asked from, Import's or Accounts', and that board comes back without it."""

import json
import re
from pathlib import Path

import pytest
from django.test import Client
from pytest_django.fixtures import DjangoCaptureOnCommitCallbacks

from ledger.models import Bank, Source, Statement, Transaction
from members.models import Member
from tests.conftest import PASSWORD, board_row, make_account, page_text
from tests.test_duplicates import (
    JUNE_1_TO_10,
    import_page,
    revolut_csv,
    transactions_page,
    upload,
)

pytestmark = pytest.mark.django_db

JUNE = revolut_csv("500", JUNE_1_TO_10)
# June 8–12, overlapping the end of JUNE.
OVERLAP = revolut_csv(
    "2444.98",
    [
        ("2026-06-08", "Bakery", "-3.20"),
        ("2026-06-10", "Mercator", "-12.34"),
        ("2026-06-12", "Petrol", "-60"),
    ],
)


@pytest.fixture
def june(logged_in_client: Client) -> Statement:
    upload(logged_in_client, ("june.csv", JUNE))
    return Statement.objects.get()


@pytest.fixture
def overlap(logged_in_client: Client, june: Statement) -> Statement:
    upload(logged_in_client, ("overlap.csv", OVERLAP), account=str(june.account_id))
    return Statement.objects.get(period_start="2026-06-08")


def delete_url(statement: Statement) -> str:
    return f"/statements/{statement.pk}/delete/"


@pytest.fixture
def other_client(django_user_model: type[Member]) -> Client:
    client = Client()
    client.force_login(django_user_model.objects.create_user(username="cene", password=PASSWORD))
    return client


def test_import_page_links_to_deleting_a_statement(
    logged_in_client: Client, june: Statement
) -> None:
    assert delete_url(june) in import_page(logged_in_client)


HTMX = {"HX-Request": "true"}


def test_confirmation_names_the_statement(logged_in_client: Client, june: Statement) -> None:
    page = page_text(logged_in_client.get(delete_url(june)).content.decode())

    assert "Delete the Ana's Revolut Statement 1–10 Jun 2026?" in page
    assert "No outcomes set by hand are lost." in page
    assert "Keep it" in page


def test_the_confirmation_says_what_the_coverage_becomes(
    logged_in_client: Client, june: Statement, overlap: Statement
) -> None:
    def said(statement: Statement) -> str:
        return page_text(logged_in_client.get(delete_url(statement)).content.decode())

    assert "The Coverage shrinks: 11–12 Jun 2026 becomes a Gap." in said(overlap)
    assert "1–7 Jun 2026 is no longer tracked." in said(june)


def test_the_confirmation_is_inline_with_htmx(logged_in_client: Client, june: Statement) -> None:
    response = logged_in_client.get(delete_url(june) + "?board=import", headers=HTMX)

    page = response.content.decode()
    assert "<html" not in page
    assert re.search(r'<button type="button" data-keep>Keep it</button>', page)
    assert re.search(
        r'<button type="submit" class="primary" data-focus>Delete Statement</button>', page
    )
    assert '<input type="hidden" name="board" value="import">' in page


def test_deleting_with_htmx_swaps_in_the_board_it_was_asked_from(
    logged_in_client: Client, june: Statement, overlap: Statement
) -> None:
    response = logged_in_client.post(delete_url(overlap), {"board": "import"}, headers=HTMX)

    page = response.content.decode()
    assert page.lstrip().startswith("<title>Import · Pursegraph</title>")
    assert 'id="board"' in page
    assert "Gap 11 Jun" in board_row(page, "Ana's Revolut")
    assert json.loads(response["HX-Trigger"])["announce"] == (
        "Deleted the Ana's Revolut Statement 8–12 Jun 2026."
    )


def test_an_admin_deleting_from_accounts_gets_the_accounts_board_back(
    admin_client: Client, june: Statement
) -> None:
    response = admin_client.post(delete_url(june), {"board": "accounts"}, headers=HTMX)
    assert response.content.decode().lstrip().startswith("<title>Accounts · Pursegraph</title>")


def test_without_js_deleting_goes_back_to_the_page_it_was_asked_from(
    admin_client: Client, june: Statement, overlap: Statement
) -> None:
    assert admin_client.post(delete_url(june), {"board": "accounts"})["Location"] == "/accounts/"
    assert admin_client.post(delete_url(overlap), {"board": "import"})["Location"] == "/import/"


def test_deleting_removes_the_statement_its_transactions_and_its_file(
    logged_in_client: Client,
    june: Statement,
    statement_files: Path,
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        response = logged_in_client.post(delete_url(june))

    assert response.status_code == 302
    assert response["Location"] == "/import/"
    assert not Statement.objects.exists()
    assert "No Transactions yet" in transactions_page(logged_in_client)
    assert not list(statement_files.rglob("*.*"))
    assert "No Statements yet" in import_page(logged_in_client)


def test_transactions_also_on_another_statement_survive(
    logged_in_client: Client, june: Statement, overlap: Statement
) -> None:
    logged_in_client.post(delete_url(june))

    page = transactions_page(logged_in_client)
    for kept in ("Bakery", "Mercator", "Petrol"):
        assert kept in page
    assert "Hisa kave" not in page
    assert sorted(Transaction.objects.values_list("description", flat=True)) == [
        "Bakery",
        "Mercator",
        "Petrol",
    ]
    assert list(Transaction.objects.get(description="Bakery").statements.all()) == [overlap]


def test_coverage_shrinks_to_the_remaining_statements(
    logged_in_client: Client, june: Statement, overlap: Statement
) -> None:
    logged_in_client.post(delete_url(june))

    assert june.account.coverage() == overlap.account.coverage()
    [covered] = june.account.coverage()
    assert (str(covered.start), str(covered.end)) == ("2026-06-08", "2026-06-12")
    assert "Covered 8–12 Jun 2026" in import_page(logged_in_client)


def test_the_deleted_file_can_be_imported_again(logged_in_client: Client, june: Statement) -> None:
    logged_in_client.post(delete_url(june))

    response = upload(logged_in_client, ("june.csv", JUNE), account=str(june.account_id))

    assert "Transactions imported from 1 file" in page_text(response.content.decode())
    assert Transaction.objects.count() == 6


def test_confirmation_counts_the_manual_outcomes_that_will_be_lost(
    logged_in_client: Client, june: Statement, overlap: Statement
) -> None:
    Transaction.objects.filter(description__in=["Salary", "Hisa kave"]).update(source=Source.MANUAL)
    # Also on the overlap, so it survives and its manual outcome isn't lost.
    Transaction.objects.filter(description="Bakery").update(source=Source.MANUAL)
    Transaction.objects.filter(description="Corner Shop").update(source=Source.RULE)

    page = logged_in_client.get(delete_url(june)).content.decode()

    assert "2 outcomes set by hand are lost." in page


def test_a_surviving_transfer_side_loses_its_counterpart(
    logged_in_client: Client, june: Statement
) -> None:
    savings = make_account("Savings", Bank.OTHER)
    salary = Transaction.objects.get(description="Salary")
    deposit = Transaction.objects.create(
        account=savings, date=salary.date, amount=-salary.amount, description="From Revolut"
    )
    for side, other in ((salary, deposit), (deposit, salary)):
        side.is_transfer, side.counterpart, side.source = True, other, Source.PAIRING
        side.save()

    logged_in_client.post(delete_url(june))

    deposit.refresh_from_db()
    assert deposit.is_transfer
    assert deposit.counterpart is None


def test_an_admin_can_delete_another_members_statement(
    admin_client: Client, june: Statement
) -> None:
    assert admin_client.get(delete_url(june)).status_code == 200

    admin_client.post(delete_url(june))

    assert not Statement.objects.exists()


def test_any_other_member_is_refused(
    logged_in_client: Client, other_client: Client, june: Statement
) -> None:
    assert other_client.get(delete_url(june)).status_code == 403
    assert other_client.post(delete_url(june)).status_code == 403

    assert Statement.objects.exists()
    assert delete_url(june) not in import_page(other_client)
