"""A fake Categorizer for the eval harness's tests: it answers from a fixed table instead of asking a model, so a
test knows the right accuracy before the run."""

from datetime import date

from ledger.evaluation import ApiSubcategory, ApiTransaction

# A Transaction's description -> (the label of the Subcategory to suggest, the confidence). A description that
# isn't here gets no Suggestion. Labels, not ids: ids differ from one test database to the next.
ANSWERS: dict[str, tuple[str, float]] = {
    "Mercator": ("Food > Groceries", 0.9),  # right
    "December salary": ("Food > Groceries", 0.6),  # wrong on purpose
    # "Spar" is missing on purpose: no Suggestion.
    "February salary": ("Income > Salary", 0.8),  # right
}


def _get_subcategory_id(subcategories: list[ApiSubcategory], label: str) -> int:
    """Returns subcategory ID from its label."""
    for subcategory in subcategories:
        if subcategory["label"] == label:
            return subcategory["id"]

    raise ValueError(f"Label {label} not found in subcategories.")


def suggest(
    subcategories: list[ApiSubcategory], transaction: ApiTransaction, as_of: date
) -> tuple[int, float] | None:
    """Returns the Suggestion `ANSWERS` holds for the Transaction's description, with the id of the Subcategory
    that has that label, or None when the description isn't in `ANSWERS`."""

    desc = transaction["description"]
    if desc not in ANSWERS:
        return None

    label, confidence = ANSWERS[desc]

    subcategory_id = _get_subcategory_id(subcategories, label)

    return subcategory_id, confidence
