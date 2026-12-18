import html
import json
import re
from datetime import date

import pytest
from django.test import Client

from ledger.models import Account, Category, Subcategory, Transaction
from members.models import Member
from tests.conftest import EUR, Params, request_params, transaction_id
from tests.test_import import upload

pytestmark = pytest.mark.django_db

ALL = [
    "Hiša kave",
    "Payment from Ana Novak",
    "Corner Shop",
    "Fee: Corner Shop",
    "To Janez Kranjc",
    "Fee: To Janez Kranjc",
    "Čevljar",
    "Mercator Žalec",
]


def shown(client: Client, **params: str | int) -> list[str]:
    page = client.get("/transactions/", params).content.decode()
    return [description for description in ALL if f">{description}<" in page]


def test_search_matches_the_description_ignoring_case_and_accents(logged_in_client: Client) -> None:
    upload(logged_in_client)

    assert shown(logged_in_client, q="corner") == ["Corner Shop", "Fee: Corner Shop"]
    assert shown(logged_in_client, q="cevljar") == ["Čevljar"]
    assert shown(logged_in_client, q="ŽALEC") == ["Mercator Žalec"]


def test_search_matches_the_counterparty(logged_in_client: Client) -> None:
    upload(logged_in_client)
    Transaction.objects.filter(description="Hiša kave").update(counterparty_name="Kavarna d.o.o.")

    assert shown(logged_in_client, q="kavarna") == ["Hiša kave"]


def test_filter_by_account(logged_in_client: Client) -> None:
    upload(logged_in_client)
    other = Account.objects.create(name="Bor's N26", bank="n26")
    Transaction.objects.filter(description="Čevljar").update(account=other)

    assert shown(logged_in_client, account=other.pk) == ["Čevljar"]


def test_filter_by_outcome(logged_in_client: Client) -> None:
    upload(logged_in_client)
    logged_in_client.post(
        f"/transactions/{transaction_id('To Janez Kranjc')}/outcome/", {"outcome": "transfer"}
    )
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    logged_in_client.post(
        f"/transactions/{transaction_id('Mercator Žalec')}/outcome/", {"outcome": groceries.pk}
    )
    food = Category.objects.get(name="Food")

    assert shown(logged_in_client, outcome="unresolved") == [
        "Hiša kave",
        "Payment from Ana Novak",
        "Corner Shop",
        "Čevljar",
    ]
    assert shown(logged_in_client, outcome="transfer") == ["To Janez Kranjc"]
    assert shown(logged_in_client, outcome=f"category-{food.pk}") == ["Mercator Žalec"]
    assert shown(logged_in_client, outcome=f"subcategory-{groceries.pk}") == ["Mercator Žalec"]


def test_filters_combine_and_stay_filled_in(logged_in_client: Client) -> None:
    upload(logged_in_client)

    page = logged_in_client.get(
        "/transactions/", {"q": "corner", "outcome": "unresolved"}
    ).content.decode()

    assert ">Corner Shop<" in page
    assert ">Fee: Corner Shop<" not in page
    assert 'value="corner"' in page
    assert re.search(r'id="f-outcome-unresolved"[^>]*aria-pressed="true"', page)


def test_no_matches_says_so(logged_in_client: Client) -> None:
    upload(logged_in_client)

    page = logged_in_client.get("/transactions/", {"q": "nothing like this"}).content.decode()

    assert "No Transactions match." in page
    assert "Set up the Household" not in page


def test_long_lists_are_paged_25_at_a_time_newest_first(logged_in_client: Client) -> None:
    account = Account.objects.create(name="Joint N26", bank="n26")
    Transaction.objects.bulk_create(
        Transaction(
            account=account, date=date(2026, 1, 1 + i % 28), amount=-1, description=f"Row {i:03}"
        )
        for i in range(120)
    )

    first = logged_in_client.get("/transactions/").content.decode()
    third = logged_in_client.get("/transactions/", request_params(page=3, q="row")).content.decode()
    last = logged_in_client.get("/transactions/", {"page": 5}).content.decode()

    assert first.count('<tr id="transaction-') == 25
    assert ">Row 027<" in first  # 28 Jan
    assert "1–25 of 120" in first
    # First, last and the current page ±1, with "…" between; the filters stay.
    assert page_numbers(third) == ["1", "2", "3", "4", "5"]
    assert 'aria-current="page" href="/transactions/?q=row&amp;page=3"' in third
    assert "51–75 of 120" in third
    assert last.count('<tr id="transaction-') == 20
    assert re.search(r'aria-disabled="true">.*Next', last)


def page_numbers(page: str) -> list[str]:
    pager = re.search(r'<span class="nums">(.*?)</span>\s*<span class="range', page, re.S)
    assert pager
    return re.findall(r">(\d+|…)</", pager[1])


def test_the_pager_elides_the_pages_far_from_the_current_one(logged_in_client: Client) -> None:
    account = Account.objects.create(name="Joint N26", bank="n26")
    Transaction.objects.bulk_create(
        Transaction(account=account, date=date(2026, 1, 1), amount=-1, description=f"Row {i}")
        for i in range(300)
    )

    page = logged_in_client.get("/transactions/", {"page": 6}).content.decode()

    assert page_numbers(page) == ["1", "…", "5", "6", "7", "…", "12"]


def test_the_summary_counts_and_totals_and_names_the_filters(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get(
        "/transactions/", {"period": "2026-09", "outcome": "unresolved"}
    ).content.decode()

    summary = text(found(r'<p id="summary".*?</p>', page))
    assert summary == (
        f"2 Transactions · 12,30{EUR} out · 45,00{EUR} in · September 2026, Awaiting review Clear filters"
    )
    assert "<title>Transactions · September 2026 · Awaiting review · Pursegraph</title>" in page


def test_the_summary_names_what_decided_them(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get("/transactions/", {"source": "manual"}).content.decode()

    assert text(found(r'<p id="summary".*?</p>', page)).endswith(
        "· Decided by Member Clear filters"
    )
    assert "<title>Transactions · Decided by Member · Pursegraph</title>" in page


def test_money_out_and_in_leave_transfers_aside(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get("/transactions/", {"period": "2026-09"}).content.decode()

    summary = text(found(r'<p id="summary".*?</p>', page))
    # 12 Transactions; the 500,00 € Transfer moved either way counts in neither.
    assert summary.startswith(f"12 Transactions · 292,30{EUR} out · 3.580,00{EUR} in")


def found(pattern: str, page: str, group: int = 0) -> str:
    """What `pattern` finds in `page` (`.` matching newlines too), or its `group`."""
    match = re.search(pattern, page, re.S)
    assert match, f"nothing matches {pattern!r}"
    return match[group]


def text(fragment: str) -> str:
    return re.sub(r"[ \t\n]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def test_each_facet_option_shows_its_count_with_the_others_held(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get(
        "/transactions/", request_params(period="2026-09", member=household["marko"].pk)
    ).content.decode()

    assert option(page, "f-period-2026-09") == ("September 2026", "3", "true")
    assert option(page, "f-period-2026-08") == ("August 2026", "1", "false")
    assert option(page, "f-member-any") == ("Everyone", "12", "false")
    assert option(page, "f-outcome-transfer") == ("Transfer", "0", "false")


def option(page: str, id: str) -> tuple[str, str, str]:
    """A facet option's label, count and whether it is pressed."""
    button = re.search(
        rf'<button[^>]*id="{id}"[^>]*aria-pressed="(\w+)">(.*?)</button>', page, re.S
    )
    assert button, f"no option {id}"
    label = text(found(r'<span class="t">(.*?)</span>', button[2], 1))
    return label, text(found(r'<span class="n fig">(.*?)</span>', button[2], 1)), button[1]


def test_a_chosen_category_opens_its_subcategories_and_picking_it_again_clears_it(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    food = Category.objects.get(name="Food")
    groceries = Subcategory.objects.get(category=food, name="Groceries")

    closed = logged_in_client.get("/transactions/").content.decode()
    opened = logged_in_client.get(
        "/transactions/", {"outcome": f"category-{food.pk}"}
    ).content.decode()

    assert f'id="f-outcome-subcategory-{groceries.pk}"' not in closed
    assert option(opened, f"f-outcome-subcategory-{groceries.pk}") == ("Groceries", "4", "false")
    chosen = found(rf'<button[^>]*id="f-outcome-category-{food.pk}"[^>]*>', opened)
    assert 'name="outcome"' not in chosen


def test_a_facet_swap_announces_the_count_and_pushes_a_tidy_address(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    response = logged_in_client.get(
        "/transactions/",
        {"period": "2026-09", "dir": "", "min": "", "q": ""},
        HTTP_HX_REQUEST="true",
        HTTP_HX_TARGET="results",
    )

    assert response["HX-Push-Url"] == "/transactions/?period=2026-09"
    assert json.loads(response["HX-Trigger"]) == {"announce": "12 Transactions"}
    assert '<div class="tabbar"' not in response.content.decode()


def test_the_pager_announces_the_page(logged_in_client: Client) -> None:
    account = Account.objects.create(name="Joint N26", bank="n26")
    Transaction.objects.bulk_create(
        Transaction(account=account, date=date(2026, 1, 1), amount=-1, description=f"Row {i}")
        for i in range(60)
    )

    response = logged_in_client.get(
        "/transactions/",
        {"page": 2},
        HTTP_HX_REQUEST="true",
        HTTP_HX_TARGET="results",
        HTTP_X_PAGER="true",
    )

    assert response["HX-Push-Url"] == "/transactions/?page=2"
    assert json.loads(response["HX-Trigger"]) == {"announce": "Page 2 of 3, 26–50 of 60"}


def test_decided_just_now_is_named_and_cleared_with_the_filters(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    transaction_ids = list(
        Transaction.objects.filter(date__month=9).values_list("pk", flat=True)[:3]
    )

    page = logged_in_client.get(
        "/transactions/",
        {"decided": ",".join(map(str, transaction_ids)), "dashboard": "period=2026-09"},
    ).content.decode()

    summary = text(found(r'<p id="summary".*?</p>', page))
    assert summary.endswith("· Decided just now · 3 Clear filters")
    assert 'class="clear-filters" href="/transactions/?dashboard=period%3D2026-09"' in page


def test_a_drill_downs_link_opens_transactions_with_a_breadcrumb_back(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    food = Category.objects.get(name="Food")
    drill = logged_in_client.get(
        "/spending/transactions/", request_params(period="2026-09", category=food.pk)
    ).content.decode()
    link = re.search(r'<a class="all" href="([^"]+)"[^>]*>([^<]*)</a>', drill)

    assert link and html.unescape(link[2]) == "All 3 in Transactions ›"
    page = logged_in_client.get(html.unescape(link[1])).content.decode()
    crumbs = found(r'<nav class="crumbs".*?</nav>', page)
    assert text(crumbs) == "Dashboard › Spending · Food · September 2026"
    assert 'href="/spending/?period=2026-09"' in crumbs
    assert page.count('<tr id="transaction-') == 3


def test_the_breadcrumb_goes_once_the_period_member_or_outcome_changes(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    food = Category.objects.get(name="Food")
    base: Params = {
        "period": "2026-09",
        "outcome": f"category-{food.pk}",
        "view": "spending",
        "mark": food.pk,
    }

    def crumbed(**changes: str | int) -> bool:
        page = logged_in_client.get(
            "/transactions/", request_params(**base, **changes)
        ).content.decode()
        return '<nav class="crumbs"' in page

    assert crumbed()
    assert crumbed(dir="out")
    page = logged_in_client.get("/transactions/", base).content.decode()
    period_form = found(r'<form class="facet".*?</form>', page)
    assert 'name="view"' not in period_form
    assert 'name="view"' in found(r'<form class="facet amount".*?</form>', page)


def test_a_rows_source_caption_gives_its_specific_reason_as_a_title(
    logged_in_client: Client,
) -> None:
    account = Account.objects.create(name="Joint N26", bank="n26")
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    Transaction.objects.create(
        account=account,
        date=date(2026, 1, 1),
        amount=-1,
        description="Hofer",
        subcategory=groceries,
        source="manual",
    )

    page = logged_in_client.get("/transactions/").content.decode()

    assert '<span class="cap" title="A Member chose it.">by hand</span>' in page


def decided_facet(page: str) -> str:
    """The Decided facet's form, inside."""
    return found(r'<form class="facet"[^>]*aria-labelledby="facet-source">(.*?)</form>', page, 1)


def test_decided_by_offers_anything_then_each_way_an_outcome_is_set(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get("/transactions/").content.decode()
    facet = decided_facet(page)

    assert text(found(r'<span id="facet-source">([^<]*)</span>', page, 1)) == "Decided by"
    assert [text(facet_label) for facet_label in re.findall(r'<span class="t">([^<]*)', facet)] == [
        "Anything",
        "Rule",
        "Categorizer",
        "Member",
        "IBAN",
        "Pairing",
    ]


def test_decided_by_has_one_info_toggle_controlling_its_notes(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get("/transactions/").content.decode()
    form = found(r'<form class="facet" id="([^"]+)"[^>]*aria-labelledby="facet-source">', page, 1)
    toggles = re.findall(r"<button[^>]*data-notes[^>]*>", page)

    assert len(toggles) == 1
    assert 'type="button"' in toggles[0]
    assert 'aria-expanded="false"' in toggles[0]
    assert f'aria-controls="{form}"' in toggles[0]
    assert 'aria-label="About how each was decided"' in toggles[0]
    assert toggles[0] in found(r'<h3 class="facet-h">(.*?)</h3>', decided_facet(page), 1)


def note(page: str, source: str) -> str:
    """The muted explanation under the Decided facet's option for `source`."""
    return text(found(rf'id="f-source-{source}".*?<small>(.*?)</small>', page, 1))


def test_the_decided_facet_says_which_transfers_by_iban_and_paired_cover(
    logged_in_client: Client,
) -> None:
    upload(logged_in_client)

    page = logged_in_client.get("/transactions/").content.decode()

    assert (
        note(page, "iban")
        == "It pays to or from another of the Household's own Accounts, so it's a Transfer."
    )
    assert note(page, "pairing") == (
        "Paired with its other side in another Account: same amount, the opposite way, "
        "within 3 days."
    )


def header(page: str, label: str) -> tuple[str | None, str | None, str | None, str]:
    """A table header's sort link, what it says it gives, its arrow and its `aria-sort` ("" if it has none); no
    link, title or arrow if it doesn't sort."""
    thead = found(r"<thead>.*?</thead>", page)
    header_cell = next(
        header_cell
        for header_cell in re.findall(r"<th.*?</th>", thead, re.S)
        if text(header_cell).startswith(label)
    )
    link = re.search(r'<a class="sort-h" href="([^"]*)"[^>]*title="([^"]*)"', header_cell)
    arrow = re.search(r'href="#i-(\w+)"', header_cell)
    aria_sort = re.search(r'aria-sort="(\w+)"', header_cell)
    return (
        html.unescape(link[1]) if link else None,
        html.unescape(link[2]) if link else None,
        arrow[1] if arrow else None,
        aria_sort[1] if aria_sort else "",
    )


def test_the_date_transaction_and_amount_headers_sort_and_a_second_click_flips(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    first = logged_in_client.get(
        "/transactions/", request_params(period="2026-09", page=2)
    ).content.decode()
    by_amount = logged_in_client.get(
        "/transactions/", {"period": "2026-09", "sort": "largest"}
    ).content.decode()

    # Newest first sorts by Date; each header keeps the filters and goes back to the first page.
    assert header(first, "Date") == (
        "/transactions/?period=2026-09&sort=oldest",
        "Sort by Date, Oldest first",
        "down",
        "descending",
    )
    assert header(first, "Transaction") == (
        "/transactions/?period=2026-09&sort=a-z",
        "Sort by Transaction, A–Z",
        "updown",
        "",
    )
    assert header(first, "Amount") == (
        "/transactions/?period=2026-09&sort=largest",
        "Sort by Amount, Largest first",
        "updown",
        "",
    )
    assert header(first, "Account") == (None, None, None, "")
    assert header(first, "Outcome") == (None, None, None, "")
    assert header(by_amount, "Amount") == (
        "/transactions/?period=2026-09&sort=smallest",
        "Sort by Amount, Smallest first",
        "down",
        "descending",
    )
    assert header(by_amount, "Date") == (
        "/transactions/?period=2026-09",
        "Sort by Date, Newest first",
        "updown",
        "",
    )


def test_an_ascending_sort_shows_the_up_arrow(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get("/transactions/", {"sort": "a-z"}).content.decode()

    assert header(page, "Transaction")[2:] == ("up", "ascending")
    assert 'id="f-sort-' not in page


def test_the_sort_order_is_kept_by_the_filters_and_isnt_one(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    page = logged_in_client.get(
        "/transactions/", {"period": "2026-09", "sort": "largest"}
    ).content.decode()

    summary = text(found(r'<p id="summary".*?</p>', page))
    assert summary.endswith("· September 2026 Clear filters")
    assert 'class="clear-filters" href="/transactions/?sort=largest"' in page
    assert '<span class="badge">1</span>' in page
    period = found(r'<form class="facet" id="facet-form-period".*?</form>', page)
    assert '<input type="hidden" name="sort" value="largest">' in period
    assert '<input type="hidden" name="sort" value="largest">' in found(
        r'<span id="search-carry">.*?</span>', page
    )
    assert "<title>Transactions · September 2026 · Pursegraph</title>" in page


def test_the_pager_keeps_the_sort_order(logged_in_client: Client) -> None:
    account = Account.objects.create(name="Joint N26", bank="n26")
    Transaction.objects.bulk_create(
        Transaction(account=account, date=date(2026, 1, 1), amount=-1 - i, description=f"Row {i}")
        for i in range(30)
    )

    page = logged_in_client.get("/transactions/", {"sort": "largest"}).content.decode()

    assert ">Row 29<" in page and ">Row 0<" not in page
    assert 'href="/transactions/?sort=largest&amp;page=2"' in page
    assert re.search(r'aria-disabled="true">.*Previous', page)


def test_a_row_changed_on_a_sorted_page_keeps_to_that_list(logged_in_client: Client) -> None:
    upload(logged_in_client)
    listed = "/transactions/?sort=largest"

    response = logged_in_client.post(
        f"/transactions/{transaction_id('Čevljar')}/outcome/",
        {"outcome": "transfer", "listed": listed},
        HTTP_HX_REQUEST="true",
    )

    assert f'name="listed" value="{html.escape(listed)}"' in response.content.decode()
