"""What an import tells the Member (docs/design/import.md, Import copy): the banner over the board, and each
Statement's domain counts."""

from dataclasses import dataclass

from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from .importer import FileResult, ImportSummary


@dataclass(frozen=True)
class Count:
    """One line of the domain counts: a figure ("64", or "No" for none) and what it counts."""

    figure: str
    text: str
    zero: bool = False
    links_review: bool = False
    """Followed by a link to the Review queue."""


def domain_counts(summary: ImportSummary) -> list[Count]:
    """The counts of one imported Statement. Zero reads "No …"; a count that only sometimes applies is left out."""
    transfers = summary.paired_count + summary.one_sided_count

    def count(number: int, text: str) -> Count:
        return Count(number_format(number, force_grouping=True), text)

    counts = [
        count(
            summary.imported_count,
            ngettext("Transaction imported", "Transactions imported", summary.imported_count),
        ),
        count(
            summary.duplicate_count,
            ngettext(
                "Duplicate skipped: already imported from an earlier Statement",
                "Duplicates skipped: already imported from an earlier Statement",
                summary.duplicate_count,
            ),
        )
        if summary.duplicate_count
        else Count(_("No"), _("Duplicates"), zero=True),
    ]
    if summary.skipped_count:
        counts.append(
            count(
                summary.skipped_count,
                ngettext(
                    "card payment still pending or declined, left out",
                    "card payments still pending or declined, left out",
                    summary.skipped_count,
                ),
            )
        )
    counts.append(
        count(
            transfers,
            ngettext(
                "Transfer recognised: %(paired)s paired, %(one_sided)s one-sided",
                "Transfers recognised: %(paired)s paired, %(one_sided)s one-sided",
                transfers,
            )
            % {"paired": summary.paired_count, "one_sided": summary.one_sided_count},
        )
        if transfers
        else Count(_("No"), _("Transfers"), zero=True)
    )
    if summary.converted_count:
        counts.append(
            count(
                summary.converted_count,
                ngettext(
                    "categorized Transaction is now a Transfer",
                    "categorized Transactions are now Transfers",
                    summary.converted_count,
                ),
            )
        )
    if summary.ambiguous_count:
        counts.append(
            count(
                summary.ambiguous_count,
                ngettext(
                    "Transfer has several possible other sides, so it waits in the Review queue",
                    "Transfers have several possible other sides, so they wait in the Review queue",
                    summary.ambiguous_count,
                ),
            )
        )
    counts.append(
        count(summary.rule_count, _("categorized by Rules"))
        if summary.rule_count
        else Count(_("No"), _("Transactions categorized by Rules"), zero=True)
    )
    counts.append(
        Count(
            number_format(summary.awaiting_count, force_grouping=True),
            ngettext(
                "waits for suggestions and review",
                "wait for suggestions and review",
                summary.awaiting_count,
            ),
            links_review=True,
        )
        if summary.awaiting_count
        else Count(_("No"), _("Transactions wait for suggestions and review"), zero=True)
    )
    return counts


@dataclass(frozen=True)
class Banner:
    """The result of an import, as the banner over the board says it."""

    headline: str
    rest: str
    """What waits for the Member: review, files needing an Account, files not imported or already imported."""
    to_review: int
    imported: bool
    """Whether any file was imported."""


def banner(results: list[FileResult], *, needs_account: int) -> Banner:
    """Returns the Banner for a set of file results, counting what was imported, waits for review, needs an Account, wasn't imported or was already imported."""
    summaries = [result.summary for result in results if result.summary]
    rejections = [result.rejection for result in results if result.rejection]
    already = sum(result.already_imported for result in rejections)
    not_imported = len(rejections) - already
    imported = sum(summary.imported_count for summary in summaries)
    to_review = sum(summary.awaiting_count for summary in summaries)
    if summaries:
        # Two counts, each with its own plural.
        headline = _("%(transactions)s %(files)s") % {
            "transactions": ngettext(
                "%(count)s Transaction imported", "%(count)s Transactions imported", imported
            )
            % {"count": number_format(imported, force_grouping=True)},
            "files": ngettext("from %(count)s file", "from %(count)s files", len(summaries))
            % {"count": len(summaries)},
        }
    else:
        headline = _("Nothing imported")
    rest = [
        ngettext("%(count)s waits for review", "%(count)s wait for review", to_review)
        % {"count": number_format(to_review, force_grouping=True)}
        if to_review
        else "",
        ngettext(
            "%(count)s file needs an Account", "%(count)s files need an Account", needs_account
        )
        % {"count": needs_account}
        if needs_account
        else "",
        ngettext("%(count)s file wasn't imported", "%(count)s files weren't imported", not_imported)
        % {"count": not_imported}
        if not_imported
        else "",
        ngettext("%(count)s was already imported", "%(count)s were already imported", already)
        % {"count": already}
        if already
        else "",
    ]
    return Banner(
        headline, _(" · ").join(part for part in rest if part), to_review, bool(summaries)
    )
