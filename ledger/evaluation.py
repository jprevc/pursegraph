"""Freezes the gold labels into a versioned labelled set, and scores a Categorizer against it offline."""

import hashlib
import importlib.util
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal, TypedDict

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import QuerySet
from django.utils import timezone
from pydantic import BaseModel

from ledger.models import Source, Subcategory, Transaction
from ledger.suggestions import detail

VERSION = 1
SPLIT_RULE = "dev: date < split_date; test: date >= split_date"


class FrozenTransaction(BaseModel):
    """One gold label, as a line of `labelled.jsonl`: the Transaction's id, booking date, signed amount,
    description and counterparty, the Subcategory a Member chose, the Categorizer's earlier Suggestion and its
    confidence (None when there was none), and `detail` as the Categorizer API sends it."""

    id: int
    date: date
    amount: Decimal
    description: str
    counterparty_name: str
    subcategory_id: int
    confidence: float | None
    suggested_subcategory_id: int | None
    detail: str


class FrozenSubcategory(BaseModel):
    """One Subcategory a Categorizer may choose, as an entry of `subcategories.json`: its Category's name, its
    own name, its id, and whether it is its Category's catch-all."""

    category_name: str
    name: str
    id: int
    is_catch_all: bool


@dataclass(frozen=True)
class SplitCounts:
    """How many gold labels a frozen set holds: in all, in dev and in test."""

    total: int
    dev: int
    test: int


class Manifest(BaseModel):
    """What a frozen set is, as `manifest.json`: its format version, split date, record fields, the day it was
    frozen, the dump it came from, the gold query and split rule, its counts, and the SHA-256 of each data
    file."""

    version: int
    split_date: str
    fields: list[str]
    frozen_at: str
    source: str
    gold_rule: str
    split_rule: str
    counts: SplitCounts
    labelled_hash: str
    subcategories_hash: str


FIELDS = list(FrozenTransaction.model_fields.keys())

Split = Literal["dev", "test"]


@dataclass(frozen=True)
class LabelledSet:
    """A frozen set read back from its folder: its manifest, its gold labels in booking order, and the
    Subcategories a Categorizer may choose from."""

    manifest: Manifest
    transactions: list[FrozenTransaction]
    subcategories: list[FrozenSubcategory]


class ApiSubcategory(TypedDict):
    """One Subcategory as the Categorizer API offers it: its id, and its label "Category > Subcategory"."""

    id: int
    label: str


class ApiTransaction(TypedDict):
    """One Transaction as the Categorizer API sends it, without `examples`: its id, "in" or "out", its amount
    without the sign and with two decimals, its description, and its detail."""

    id: int
    direction: Literal["in", "out"]
    amount: str
    description: str
    detail: str


# A Categorizer's `suggest(subcategories, transaction, as_of)`: a Suggestion (Subcategory id, confidence), or None.
Suggest = Callable[[list[ApiSubcategory], ApiTransaction, date], tuple[int, float] | None]


class Prediction(BaseModel):
    """One line of `predictions.jsonl`: the Transaction's id, the Subcategory a Member chose, the one the
    Categorizer suggested (None when it suggested none) with its confidence, and whether the two are the same."""

    id: int
    gold_subcategory_id: int
    predicted_subcategory_id: int | None
    confidence: float | None
    correct: bool


def freeze(out: Path, split_date: date, source: str) -> Manifest:
    """Writes the gold labels, the Subcategories and their manifest as a new frozen set in `out`, and returns the
    manifest. Gold labels are the Transactions a Member categorized by hand into a Subcategory.

    :param out: the folder for the new set; it must not exist yet.
    :param split_date: the first day of the test split; earlier Transactions are dev.
    :param source: what the database was restored from, such as the dump's file name.
    :returns: the manifest, as written to `out / "manifest.json"`.
    :raises RuntimeError: when a gold label's Subcategory isn't among the Subcategories.
    :raises FileExistsError: when `out` exists; a frozen set is never overwritten.
    """
    gold = _gold_transactions()
    subcategories = _subcategories()
    gold_ids = {t.subcategory_id for t in gold if t.subcategory_id is not None}
    if missing := gold_ids - {s.id for s in subcategories}:
        raise RuntimeError(
            f"Some gold Subcategories aren't among the Subcategories: {sorted(missing)}"
        )

    out.mkdir(exist_ok=False, parents=True)
    labelled_path = out / "labelled.jsonl"
    with labelled_path.open("w", encoding="utf-8") as f:
        for t in gold:
            f.write(json.dumps(_frozen(t).model_dump(mode="json"), cls=DjangoJSONEncoder) + "\n")
    subcategories_path = out / "subcategories.json"
    with subcategories_path.open("w", encoding="utf-8") as f:
        json.dump([s.model_dump(mode="json") for s in subcategories], f, indent=2)

    dev = sum(1 for t in gold if t.date < split_date)
    manifest = Manifest(
        version=VERSION,
        split_date=split_date.isoformat(),
        fields=FIELDS,
        frozen_at=timezone.localdate().isoformat(),
        source=source,
        gold_rule=str(gold.query),
        split_rule=SPLIT_RULE,
        counts=SplitCounts(total=len(gold), dev=dev, test=len(gold) - dev),
        labelled_hash=_sha256(labelled_path),
        subcategories_hash=_sha256(subcategories_path),
    )
    with (out / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(manifest.model_dump(mode="json"), f, indent=2)
    return manifest


def _gold_transactions() -> "QuerySet[Transaction]":
    """Returns the gold labels, manual outcomes that are a Subcategory, in booking order and already fetched, so
    the check, the file and the counts all see the same rows."""
    gold = Transaction.objects.filter(source=Source.MANUAL, subcategory__isnull=False).order_by(
        "date", "id"
    )
    list(gold)  # fills the QuerySet's result cache
    return gold


def _subcategories() -> list[FrozenSubcategory]:
    """Returns every Subcategory, by id."""
    return [
        FrozenSubcategory(
            category_name=s.category.name, name=s.name, id=s.pk, is_catch_all=s.is_catch_all
        )
        for s in Subcategory.objects.select_related("category").order_by("id")
    ]


def _frozen(t: Transaction) -> FrozenTransaction:
    """Returns the gold label `t` as a frozen record."""
    if t.subcategory_id is None:
        raise ValueError(f"Transaction {t.pk} has no Subcategory, so it isn't a gold label.")
    return FrozenTransaction(
        id=t.pk,
        date=t.date,
        amount=t.amount,
        description=t.description,
        counterparty_name=t.counterparty_name,
        subcategory_id=t.subcategory_id,
        confidence=t.confidence,
        suggested_subcategory_id=t.suggested_subcategory_id,
        detail=detail(t),
    )


def _sha256(path: Path) -> str:
    """Returns the SHA-256 of the file at `path`, in hex."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_set(path: Path) -> LabelledSet:
    """Returns the frozen set in the folder `path`, after checking both data files against the manifest's hashes.

    :param path: a folder `freeze` wrote, such as `~/.local/share/pursegraph-eval/v1`.
    :returns: the manifest, the gold labels in file order, and the Subcategories.
    :raises ValueError: when a data file's SHA-256 differs from the manifest's; the set was changed after it
        was frozen, so a score on it wouldn't be a score on that version.
    """

    manifest = _read_manifest(path)

    if manifest.labelled_hash != _sha256(path / "labelled.jsonl"):
        raise ValueError("Computed transactions data hash is not equal to stored one.")

    if manifest.subcategories_hash != _sha256(path / "subcategories.json"):
        raise ValueError("Computed subcategories hash is not equal to stored one.")

    transactions = _read_transactions(path)

    with (path / "subcategories.json").open("r", encoding="utf-8") as f:
        subcategories = [FrozenSubcategory(**entry) for entry in json.load(f)]

    return LabelledSet(manifest=manifest, transactions=transactions, subcategories=subcategories)


def _read_manifest(path: Path) -> Manifest:
    """Returns the manifest in the folder `path`, with its counts as `SplitCounts`."""
    with (path / "manifest.json").open("r", encoding="utf-8") as f:
        return Manifest(**json.load(f))


def _read_transactions(path: Path) -> list[FrozenTransaction]:
    """Returns the gold labels in `labelled.jsonl` in the folder `path`, one per line, with the date as a `date`
    and the amount as a `Decimal`."""

    with (path / "labelled.jsonl").open("r", encoding="utf-8") as f:
        return [FrozenTransaction.model_validate_json(line) for line in f.readlines()]


def in_split(
    transactions: list[FrozenTransaction], split_date: date, split: Split
) -> list[FrozenTransaction]:
    """Returns the gold labels in `split`, in their order: dev before `split_date`, test from it on."""
    if split == "dev":
        return [transaction for transaction in transactions if transaction.date < split_date]

    return [transaction for transaction in transactions if transaction.date >= split_date]


def api_subcategories(subcategories: list[FrozenSubcategory]) -> list[ApiSubcategory]:
    """Returns the Subcategories as the Categorizer API offers them, labelled as `suggestions.label` does."""
    return [ApiSubcategory(id=s.id, label=f"{s.category_name} > {s.name}") for s in subcategories]


def api_transaction(transaction: FrozenTransaction) -> ApiTransaction:
    """Returns the gold label as the Categorizer API sends a Transaction: no answer in it, "in" for a positive
    amount and "out" otherwise, as `suggestions._direction` decides, and the amount without its sign."""
    return ApiTransaction(
        id=transaction.id,
        direction="in" if transaction.amount > 0 else "out",
        amount=f"{abs(transaction.amount):.2f}",
        description=transaction.description,
        detail=transaction.detail,
    )


def load_categorizer(path: Path) -> Suggest:
    """Returns the `suggest` function of the Python file `path`, loaded as a module of its own.

    :raises FileNotFoundError: when there is no file at `path`.
    :raises ValueError: when the file can't be loaded as a module, or has no `suggest` function.
    """
    spec = importlib.util.spec_from_file_location(path.stem, str(path))

    if spec is None or spec.loader is None:
        raise ValueError(f"Categorizer module on path {path} could not be opened.")

    categorizer_module = importlib.util.module_from_spec(spec)

    spec.loader.exec_module(categorizer_module)

    suggest_func = getattr(categorizer_module, "suggest", None)
    if suggest_func is None or not callable(suggest_func):
        raise ValueError("Module has no suggest function.")

    return suggest_func


def score(
    transactions: list[FrozenTransaction],
    subcategories: list[FrozenSubcategory],
    suggest: Suggest,
    predictions_path: Path,
) -> list[Prediction]:
    """Asks the Categorizer `suggest` about each gold label, writes each Prediction to `predictions_path` as a
    JSON line as soon as it has it, and returns the Predictions in the same order.

    The Categorizer is told each Transaction's booking date as `as_of`, so it may use only the labels from
    before that day.

    :param transactions: the gold labels to score, usually one split.
    :param subcategories: the Subcategories the Categorizer may choose from.
    :param suggest: the Categorizer, as `load_categorizer` returns it.
    :param predictions_path: the `predictions.jsonl` to write; it must not exist yet.
    :returns: one Prediction per gold label.
    """
    api_subcats = api_subcategories(subcategories)

    with predictions_path.open("x") as f:
        predictions: list[Prediction] = []
        for t in transactions:
            suggestion_raw = suggest(api_subcats, api_transaction(t), t.date)
            if suggestion_raw is None:
                suggestion: tuple[int | None, float | None] = (None, None)
            else:
                suggestion = suggestion_raw

            prediction = Prediction(
                id=t.id,
                gold_subcategory_id=t.subcategory_id,
                predicted_subcategory_id=suggestion[0],
                confidence=suggestion[1],
                correct=t.subcategory_id == suggestion[0],
            )

            predictions.append(prediction)

            f.write(prediction.model_dump_json() + "\n")
            f.flush()

    return predictions


def accuracy(predictions: list[Prediction]) -> float:
    """Returns the share of Predictions that are correct, from 0 to 1.

    :raises ValueError: when there are no Predictions; an accuracy of nothing is not 0.
    """
    if not predictions:
        raise ValueError("Predictions list should not be empty.")

    return sum(prediction.correct for prediction in predictions) / len(predictions)
