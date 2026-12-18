import hashlib
import json
from datetime import date
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from ledger import evaluation
from ledger.models import Account, Source, Subcategory, Transaction
from tests.conftest import make_account

pytestmark = pytest.mark.django_db


def _create_transaction(
    account: Account,
    day: date,
    description: str,
    *,
    amount: str = "-10.00",
    subcategory: Subcategory | None = None,
    source: str = "",
    is_transfer: bool = False,
    is_split: bool = False,
) -> None:
    """Creates a Transaction on `account` with the given outcome; with none, it is unresolved."""
    Transaction.objects.create(
        account=account,
        date=day,
        amount=amount,
        description=description,
        subcategory=subcategory,
        source=source,
        is_transfer=is_transfer,
        is_split=is_split,
    )


@pytest.fixture
def labelled() -> None:
    """Invented Transactions around 2026-01-01. Only the ones a Member categorized by hand are gold labels:
    two before that day, two on or after it. The rest must stay out of the frozen set."""
    account = make_account("Cash", "other")
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    salary = Subcategory.objects.get(category__name="Income", name="Salary")

    # Gold: categorized by hand.
    _create_transaction(
        account, date(2025, 11, 3), "Mercator", subcategory=groceries, source=Source.MANUAL
    )
    _create_transaction(
        account,
        date(2025, 12, 15),
        "December salary",
        amount="2000.00",
        subcategory=salary,
        source=Source.MANUAL,
    )
    _create_transaction(  # on the split date
        account, date(2026, 1, 1), "Spar", subcategory=groceries, source=Source.MANUAL
    )
    _create_transaction(
        account,
        date(2026, 2, 15),
        "February salary",
        amount="2000.00",
        subcategory=salary,
        source=Source.MANUAL,
    )

    # Not gold: the outcome came from elsewhere, or a hand-made outcome isn't a Subcategory.
    _create_transaction(
        account, date(2025, 11, 10), "Lidl", subcategory=groceries, source=Source.RULE
    )
    _create_transaction(
        account, date(2026, 2, 1), "Hofer", subcategory=groceries, source=Source.CATEGORIZER
    )
    _create_transaction(
        account, date(2025, 12, 20), "To savings", is_transfer=True, source=Source.MANUAL
    )
    _create_transaction(
        account, date(2026, 2, 5), "Shared dinner", is_split=True, source=Source.MANUAL
    )
    _create_transaction(account, date(2026, 3, 1), "Unknown shop")  # unresolved


def _run_freeze(output_path: Path, split_date: str) -> None:
    """Runs `eval_categorizer freeze` into `output_path`, as from the shell."""
    call_command(
        "eval_categorizer",
        "freeze",
        str(output_path),
        "--split-date",
        split_date,
        "--source",
        "test.dump",
    )


def test_freeze_writes_a_manifest(tmp_path: Path, labelled: None) -> None:
    _run_freeze(tmp_path / "v1", "2026-01-01")

    manifest_path = tmp_path / "v1" / "manifest.json"
    subcategories_path = tmp_path / "v1" / "subcategories.json"
    labelled_path = tmp_path / "v1" / "labelled.jsonl"

    assert manifest_path.exists()
    assert subcategories_path.exists()
    assert labelled_path.exists()

    manifest = json.loads(manifest_path.read_text())
    assert manifest["counts"] == {"total": 4, "dev": 2, "test": 2}
    assert manifest["labelled_hash"] == hashlib.sha256(labelled_path.read_bytes()).hexdigest()


def test_only_manual_subcategories(tmp_path: Path) -> None:
    account = make_account("Cash", "other")
    salary = Subcategory.objects.get(category__name="Income", name="Salary")
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    _create_transaction(
        account, date(2025, 11, 10), "Groceries", subcategory=groceries, source=Source.MANUAL
    )
    _create_transaction(
        account, date(2025, 11, 10), "Salary", subcategory=salary, source=Source.RULE
    )

    _run_freeze(tmp_path / "v1", "2025-11-02")

    labelled_path = tmp_path / "v1" / "labelled.jsonl"
    json_lines = [json.loads(line) for line in labelled_path.read_text().splitlines()]

    assert len(json_lines) == 1
    assert json_lines[0]["description"] == "Groceries"
    assert json_lines[0]["subcategory_id"] == groceries.pk


FAKE_CATEGORIZER = Path(__file__).parent / "fixtures" / "fake_categorizer.py"

# The API's keys for a Transaction: no gold label, no earlier Suggestion.
API_TRANSACTION_KEYS = {"id", "direction", "amount", "description", "detail"}


class _RecordingCategorizer:
    """A Categorizer that suggests nothing and keeps every call it gets, so a test can check what the harness
    told it."""

    def __init__(self) -> None:
        self.calls: list[
            tuple[list[evaluation.ApiSubcategory], evaluation.ApiTransaction, date]
        ] = []

    def suggest(
        self,
        subcategories: list[evaluation.ApiSubcategory],
        transaction: evaluation.ApiTransaction,
        as_of: date,
    ) -> tuple[int, float] | None:
        self.calls.append((subcategories, transaction, as_of))
        return None


def _run_score(
    set_path: Path, split: str, out: Path, *, categorizer: Path = FAKE_CATEGORIZER
) -> str:
    """Runs `eval_categorizer score` on `set_path` with the fake Categorizer, or with `categorizer`, as from the
    shell, and returns what it printed."""
    printed = StringIO()
    call_command(
        "eval_categorizer",
        "score",
        str(set_path),
        "--categorizer",
        str(categorizer),
        "--split",
        split,
        "--out",
        str(out),
        stdout=printed,
    )
    return printed.getvalue()


def _read_predictions(run: Path) -> list[dict[str, int | float | bool | None]]:
    """Returns the lines of the run's `predictions.jsonl`, in order."""
    return [json.loads(line) for line in (run / "predictions.jsonl").read_text().splitlines()]


def _record_dev_calls(tmp_path: Path) -> _RecordingCategorizer:
    """Freezes the `labelled` Transactions with dev up to 2026-02-01 (Mercator, December salary and Spar), scores
    dev with a recording Categorizer, and returns it."""
    _run_freeze(tmp_path / "v1", "2026-02-01")
    labelled_set = evaluation.read_set(tmp_path / "v1")
    dev = evaluation.in_split(labelled_set.transactions, date(2026, 2, 1), "dev")
    categorizer = _RecordingCategorizer()
    evaluation.score(
        dev, labelled_set.subcategories, categorizer.suggest, tmp_path / "predictions.jsonl"
    )
    return categorizer


def _pk(description: str) -> int:
    """Returns the id of the Transaction with this description."""
    return Transaction.objects.get(description=description).pk


def test_score_prints_the_share_of_suggestions_matching_the_gold_label(
    tmp_path: Path, labelled: None
) -> None:
    _run_freeze(tmp_path / "v1", "2026-02-01")

    printed = _run_score(tmp_path / "v1", "dev", tmp_path / "run")

    # The fake is right about Mercator, wrong about December salary, and has nothing for Spar.
    assert "Accuracy: 33.3% on 3 dev Transactions" in printed


def test_score_writes_one_prediction_per_gold_label(tmp_path: Path, labelled: None) -> None:
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    salary = Subcategory.objects.get(category__name="Income", name="Salary")
    _run_freeze(tmp_path / "v1", "2026-02-01")

    _run_score(tmp_path / "v1", "dev", tmp_path / "run")

    assert _read_predictions(tmp_path / "run") == [
        {
            "id": _pk("Mercator"),
            "gold_subcategory_id": groceries.pk,
            "predicted_subcategory_id": groceries.pk,
            "confidence": 0.9,
            "correct": True,
        },
        {
            "id": _pk("December salary"),
            "gold_subcategory_id": salary.pk,
            "predicted_subcategory_id": groceries.pk,
            "confidence": 0.6,
            "correct": False,
        },
        {
            "id": _pk("Spar"),
            "gold_subcategory_id": groceries.pk,
            "predicted_subcategory_id": None,
            "confidence": None,
            "correct": False,
        },
    ]


def test_categorizer_is_told_each_booking_date_as_as_of(tmp_path: Path, labelled: None) -> None:
    categorizer = _record_dev_calls(tmp_path)

    assert [as_of for _, _, as_of in categorizer.calls] == [
        date(2025, 11, 3),
        date(2025, 12, 15),
        date(2026, 1, 1),
    ]


def test_categorizer_is_told_only_the_api_fields(tmp_path: Path, labelled: None) -> None:
    categorizer = _record_dev_calls(tmp_path)

    assert len(categorizer.calls) == 3
    for subcategories, transaction, _ in categorizer.calls:
        assert set(transaction) == API_TRANSACTION_KEYS
        assert all(set(offered) == {"id", "label"} for offered in subcategories)
    assert {
        "id": Subcategory.objects.get(category__name="Food", name="Groceries").pk,
        "label": "Food > Groceries",
    } in categorizer.calls[0][0]


def test_a_transaction_on_the_split_date_is_test_not_dev(tmp_path: Path, labelled: None) -> None:
    _run_freeze(tmp_path / "v1", "2026-01-01")

    _run_score(tmp_path / "v1", "dev", tmp_path / "dev")
    _run_score(tmp_path / "v1", "test", tmp_path / "test")

    # Spar is booked on the split date itself.
    assert [line["id"] for line in _read_predictions(tmp_path / "dev")] == [
        _pk("Mercator"),
        _pk("December salary"),
    ]
    assert [line["id"] for line in _read_predictions(tmp_path / "test")] == [
        _pk("Spar"),
        _pk("February salary"),
    ]


def test_a_changed_labelled_file_is_refused(tmp_path: Path, labelled: None) -> None:
    _run_freeze(tmp_path / "v1", "2026-02-01")
    labelled_path = tmp_path / "v1" / "labelled.jsonl"
    labelled_path.write_text(labelled_path.read_text().replace("Mercator", "Mercatox"))

    with pytest.raises(CommandError, match="hash"):
        _run_score(tmp_path / "v1", "dev", tmp_path / "run")
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize(
    ("amount", "direction", "shown"),
    [
        (Decimal("-10.5"), "out", "10.50"),
        (Decimal("2000"), "in", "2000.00"),
        (Decimal("0.00"), "out", "0.00"),
    ],
)
def test_api_transaction_gives_direction_and_amount_without_sign(
    amount: Decimal, direction: str, shown: str
) -> None:
    frozen = evaluation.FrozenTransaction(
        id=7,
        date=date(2025, 11, 3),
        amount=amount,
        description="Mercator",
        counterparty_name="",
        subcategory_id=12,
        confidence=0.9,
        suggested_subcategory_id=12,
        detail="Ljubljana",
    )

    assert evaluation.api_transaction(frozen) == {
        "id": 7,
        "direction": direction,
        "amount": shown,
        "description": "Mercator",
        "detail": "Ljubljana",
    }


def test_accuracy_of_no_predictions_is_an_error() -> None:
    with pytest.raises(ValueError):
        evaluation.accuracy([])


def test_a_categorizer_file_without_suggest_is_refused(tmp_path: Path, labelled: None) -> None:
    _run_freeze(tmp_path / "v1", "2026-02-01")
    no_suggest = tmp_path / "no_suggest.py"
    no_suggest.write_text("def categorize():\n    return None\n")

    with pytest.raises(CommandError, match="no suggest function"):
        _run_score(tmp_path / "v1", "dev", tmp_path / "run", categorizer=no_suggest)
    assert not (tmp_path / "run").exists()


def test_a_missing_categorizer_file_is_refused(tmp_path: Path, labelled: None) -> None:
    _run_freeze(tmp_path / "v1", "2026-02-01")

    with pytest.raises(CommandError, match="isn't a file"):
        _run_score(tmp_path / "v1", "dev", tmp_path / "run", categorizer=tmp_path / "missing.py")


def test_a_folder_without_a_manifest_is_refused(tmp_path: Path) -> None:
    (tmp_path / "not-a-set").mkdir()

    with pytest.raises(CommandError, match="isn't a frozen set"):
        _run_score(tmp_path / "not-a-set", "dev", tmp_path / "run")


def test_an_existing_run_folder_is_never_overwritten(tmp_path: Path, labelled: None) -> None:
    _run_freeze(tmp_path / "v1", "2026-02-01")
    _run_score(tmp_path / "v1", "dev", tmp_path / "run")
    first = (tmp_path / "run" / "predictions.jsonl").read_text()

    with pytest.raises(CommandError, match="never overwritten"):
        _run_score(tmp_path / "v1", "dev", tmp_path / "run")
    assert (tmp_path / "run" / "predictions.jsonl").read_text() == first
