import hashlib
import json
from datetime import date

import pytest
from django.core.management import call_command

from ledger.models import Source, Subcategory, Transaction
from tests.conftest import make_account

pytestmark = pytest.mark.django_db


@pytest.fixture
def labelled():
    """Invented Transactions around SPLIT_DATE. Only the ones a Member categorized by hand are gold labels:
    two before the split, two on or after it. The rest must stay out of the frozen set."""
    account = make_account("Cash", "other")
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    salary = Subcategory.objects.get(category__name="Income", name="Salary")

    def row(day, description, amount="-10.00", **outcome):
        Transaction.objects.create(
            account=account, date=day, amount=amount, description=description, **outcome
        )

    # Gold: categorized by hand.
    row(date(2025, 11, 3), "Mercator", subcategory=groceries, source=Source.MANUAL)
    row(date(2025, 12, 15), "December salary", "2000.00", subcategory=salary, source=Source.MANUAL)
    row(date(2026, 1, 1), "Spar", subcategory=groceries, source=Source.MANUAL)  # on the split date
    row(date(2026, 2, 15), "February salary", "2000.00", subcategory=salary, source=Source.MANUAL)

    # Not gold: the outcome came from elsewhere, or a hand-made outcome isn't a Subcategory.
    row(date(2025, 11, 10), "Lidl", subcategory=groceries, source=Source.RULE)
    row(date(2026, 2, 1), "Hofer", subcategory=groceries, source=Source.CATEGORIZER)
    row(date(2025, 12, 20), "To savings", is_transfer=True, source=Source.MANUAL)
    row(date(2026, 2, 5), "Shared dinner", is_split=True, source=Source.MANUAL)
    row(date(2026, 3, 1), "Unknown shop")  # unresolved


def run_freeze(output_path, split_date):
    call_command(
        "eval_categorizer",
        "freeze",
        output_path,
        "--split-date",
        split_date,
        "--source",
        "test.dump",
    )


def test_freeze_writes_a_manifest(tmp_path, labelled):

    run_freeze(str(tmp_path / "v1"), "2026-01-01")

    manifest_path = tmp_path / "v1" / "manifest.json"
    subcategories_path = tmp_path / "v1" / "subcategories.json"
    labelled_path = tmp_path / "v1" / "labelled.jsonl"

    assert manifest_path.exists()
    assert subcategories_path.exists()
    assert labelled_path.exists()

    manifest = json.loads(manifest_path.read_text())
    assert manifest["counts"] == {"total": 4, "dev": 2, "test": 2}
    assert manifest["labelled_hash"] == hashlib.sha256(labelled_path.read_bytes()).hexdigest()


def test_only_manual_subcategories(tmp_path):

    account = make_account("Cash", "other")

    def row(day, description, amount="-10.00", **outcome):
        Transaction.objects.create(
            account=account, date=day, amount=amount, description=description, **outcome
        )

    salary = Subcategory.objects.get(category__name="Income", name="Salary")
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    row(date(2025, 11, 10), "Groceries", subcategory=groceries, source=Source.MANUAL)
    row(date(2025, 11, 10), "Salary", subcategory=salary, source=Source.RULE)

    run_freeze(str(tmp_path / "v1"), "2025-11-02")

    labelled_path = tmp_path / "v1" / "labelled.jsonl"

    json_lines = [json.loads(line) for line in labelled_path.read_text().splitlines()]

    assert len(json_lines) == 1
    assert json_lines[0]["description"] == "Groceries"
    assert json_lines[0]["subcategory_id"] == groceries.pk
