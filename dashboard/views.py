"""Dashboard pages: each view, its drill-down and its filter controls."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from django.db.models import QuerySet
from django.http import Http404, QueryDict
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from ledger import facets, outcomes
from ledger.models import Transaction
from ledger.setup import in_setup_mode, others_invited
from pursegraph.htmx import announce, wants_the_fragment_alone

from . import completeness, queries
from .periods import UNIT_NAMES, Period
from .templatetags.hues import hue

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


@dataclass(frozen=True)
class View:
    """A dashboard view at /<path>/, its drill-down at /<path>/transactions/; their URL names are `name` and
    "<name>_transactions"."""

    name: str
    path: str
    label: "StrOrPromise"
    # The drill-down's query parameter naming the chart mark.
    mark_param: str = "key"
    default_period: Callable[[], Period] = Period.default
    # The period units its selector offers.
    units: tuple[str, ...] = UNIT_NAMES

    def named_period(self, params) -> Period:
        """The Period a request's query names, or the default one: what the view carries to the others."""
        return Period.from_query(params, default=self.default_period)

    def period_in(self, params) -> Period:
        """The Period the view shows for a request's query: the one it names, with a unit the view doesn't offer
        read as the default's unit holding it, so a month on Category trends is the 12 months ending with it."""
        period = self.named_period(params)
        if period.unit not in self.units:
            return period.as_unit(self.default_period().unit)
        return period


VIEWS = {
    dashboard_view.name: dashboard_view
    for dashboard_view in [
        View("spending", "spending", _("Spending"), "category"),
        View("cashflow", "cashflow", _("Cash flow")),
        # A month is a single point on each line, which shows no trend.
        View(
            "trends",
            "trends",
            _("Category trends"),
            default_period=Period.last_12_months,
            units=tuple(unit for unit in UNIT_NAMES if unit != "month"),
        ),
        View("per_member", "per-member", _("Per Member")),
        View("money_flow", "money-flow", _("Money flow")),
    ]
}


def _view(name: str) -> View:
    if name not in VIEWS:
        raise Http404
    return VIEWS[name]


def dashboard(request):
    """The landing page: Spending."""
    return show(request, "spending")


def _filter_query(filters: queries.Filters) -> str:
    """The filters as query parameters to append to a link that names its period: "&member=…&account=…"."""
    return f"&{urlencode(filters.params)}" if filters.params else ""


def carried_queries(carried: list[tuple[str, str]]) -> dict[str, str]:
    """What the sidebar's links add to carry a period chosen and the filters: the dashboard views' links name them
    directly, and the other pages' links hold them in one `dashboard` parameter, apart from their own (the
    Transactions page has an `account` of its own), so that their links back to the views can name them again."""
    return {
        "carried_query": f"?{urlencode(carried)}" if carried else "",
        "carried_page_query": f"?{urlencode({'dashboard': urlencode(carried)})}" if carried else "",
    }


def _period_chosen(params) -> bool:
    return bool(params.get("period") or params.get("from"))


def _carried(
    period: Period, period_chosen: bool, filters: queries.Filters
) -> list[tuple[str, str]]:
    """The query parameters that carry a period, if one is chosen, and the filters to the other views."""
    return ([("period", period.token)] if period_chosen else []) + filters.params


def carried_params(params) -> list[tuple[str, str]]:
    """The query parameters that carry a request's period, if one is chosen, and its filters to the other views."""
    return _carried(
        Period.from_query(params), _period_chosen(params), queries.Filters.from_query(params)
    )


def _announcement(
    dashboard_view: View, period: Period, filters: queries.Filters, members, accounts
) -> str:
    """What a view swapped in announces: the view, its period and whose Accounts it shows, without figures
    ("Spending, September 2026, Ana's Accounts")."""
    parts = [str(dashboard_view.label), period.label]
    # Per Member compares every Member, so it ignores the Member filter.
    if filters.member and dashboard_view.name != "per_member":
        label = dict(members)[filters.member]
        parts.append(
            str(_("Joint Accounts"))
            if filters.member == queries.JOINT
            else _("%(member)s's Accounts") % {"member": label}
        )
    if len(filters.accounts) == 1:
        parts += [account.name for account in accounts if account.pk in filters.accounts]
    elif filters.accounts:
        count = len(filters.accounts)
        parts.append(ngettext("%(count)d Account", "%(count)d Accounts", count) % {"count": count})
    # A list of the parts, as a translation may join them otherwise.
    return str(_(", ")).join(parts)


def get_started(request):
    """Until the first Statement, the Dashboard sets up the Household: four steps, the invite step for admins only."""
    invite = request.user.is_admin
    invited = invite and others_invited()
    shown = 4 if invite else 3
    # Installed is always done; importing ends setup mode, and the Review queue waits for it.
    done = 1 + invited
    return render(
        request,
        "dashboard/get_started.html",
        {
            "invite": invite,
            "invited": invited,
            "shown": shown,
            "done": done,
            "done_percent": round(100 * done / shown),
        },
    )


def show(request, view: str):
    """A dashboard view, or where to start on an empty installation."""
    dashboard_view = _view(view)
    if in_setup_mode():
        return get_started(request)
    period = dashboard_view.period_in(request.GET)
    filters = queries.Filters.from_query(request.GET)
    filter_query = _filter_query(filters)
    # A period chosen carries to the other views too; otherwise each opens on its own default.
    period_chosen = _period_chosen(request.GET)
    data = queries.view_data(dashboard_view.name, period, filters)
    heeded = queries.heeded(dashboard_view.name, filters)
    tracking = completeness.Tracking(heeded.included())
    period_completeness = tracking.completeness(period)
    household_start = completeness.household_start()
    # A period wholly Not tracked shows the Not tracked card instead (a Not tracked month needs a first Coverage day).
    not_tracked = (
        completeness.not_tracked(period, tracking, household_start)
        if household_start and period_completeness.state == completeness.NOT_TRACKED
        else None
    )
    view_template = f"dashboard/_{dashboard_view.name}.html"
    choices = queries.filter_choices()
    members, accounts = choices.members, choices.accounts
    # A mark's drill-down address is `drill` plus its key.
    chart = {
        **data.chart,
        "drill": f"{reverse(dashboard_view.name + '_transactions')}?period={period.token}{filter_query}"
        f"&{dashboard_view.mark_param}=",
        # What the charts say besides the data: in tooltips, and on the bands behind incomplete months.
        "words": {
            "total": _("Total"),
            "of_money_in": _("%(share)s of money in"),
            "partial": _("Partial"),
            "partly_tracked": _("Partly tracked"),
            "in_progress": _("So far"),
            "so_far": _("%(month)s (so far)"),
        },
    }
    # A chart over months says how complete each one is.
    if "keys" in chart:
        completeness.mark_months(chart, period_completeness)
    context = {
        "view": dashboard_view.name,
        "view_label": dashboard_view.label,
        # Most specific first, as every page title.
        "page_title": f"{dashboard_view.label} · {period.label}",
        "view_url": reverse(dashboard_view.name),
        "period": period,
        "period_units": period.units(dashboard_view.units),
        # The stepper stops at the period holding the Household's first Coverage day.
        "first_period": bool(household_start and period.start <= household_start),
        "period_chosen": period_chosen,
        "filters": filters,
        "filter_query": filter_query,
        "members": members,
        "accounts": accounts,
        # As the query names it, not as this view shows it: a month passed through Category trends stays a month.
        **carried_queries(
            _carried(dashboard_view.named_period(request.GET), period_chosen, filters)
        ),
        "data": data,
        "tiles": queries.tiles(dashboard_view.name, period, filters),
        "not_comparable": completeness.not_comparable(period, tracking),
        "completeness": period_completeness,
        "not_tracked": not_tracked,
        "awaiting_review": queries.awaiting_review(period, heeded),
        # A Member who owns no Account alone has no Bucket yet: their first steps lead to one.
        "first_steps": str(request.user.pk) not in dict(members),
        "chart": chart,
        "views": VIEWS.values(),
        "view_template": view_template,
        # Swapped in alone, the view also brings the sidebar's links, so that they carry its period and filters.
        "swap_nav": wants_the_fragment_alone(request),
    }
    if not wants_the_fragment_alone(request):
        response = render(request, "dashboard/dashboard.html", context)
    elif request.headers.get("HX-Target") == "numbers":
        # The numbers refetched after an outcome changed in the drill-down, whose save speaks for itself.
        response = render(request, view_template, context)
    else:
        # Swapped in by a tab, the period or a filter, which keep their focus: the new state is announced.
        response = announce(
            render(request, view_template, context),
            _announcement(dashboard_view, period, filters, members, accounts),
        )
    patch_vary_headers(response, ["HX-Request", "HX-History-Restore-Request"])
    return response


@dataclass(frozen=True, kw_only=True)
class DrillQuery:
    """What a drill-down's query names: its `period`, its `filters` and the `mark` it drills into."""

    period: Period
    filters: queries.Filters
    mark: str


def _drill_query(dashboard_view: View, query: QueryDict) -> DrillQuery:
    """Returns what a drill-down's `query` names: its period, its filters and its mark."""
    return DrillQuery(
        period=dashboard_view.period_in(query),
        filters=queries.Filters.from_query(query),
        mark=query.get(dashboard_view.mark_param, ""),
    )


def drill_rows(view: str, query: QueryDict) -> QuerySet[Transaction]:
    """The drill-down's Transactions for its `query`, each with what it counts there."""
    dashboard_view = _view(view)
    drill_query = _drill_query(dashboard_view, query)
    drill_transactions = queries.drill_down(
        dashboard_view.name, drill_query.period, drill_query.filters, drill_query.mark
    ).select_related("account", "subcategory__category")
    return drill_transactions.order_by(*_ordering(query))


# The drill-down lists its Transactions oldest first unless `sort` names another order.
DRILL_DEFAULT_SORT = "oldest"


def _sort(query: QueryDict) -> str:
    """The sort order `query` names, the drill-down's default if it names none or one that isn't."""
    sort = query.get("sort", "")
    return sort if sort in facets.SORTS else DRILL_DEFAULT_SORT


def _ordering(query: QueryDict) -> tuple:
    """What the drill-down's `query` orders its Transactions by."""
    return facets.SORTS[_sort(query)][1]


def transactions(request, view: str):
    """The drill-down: the Transactions behind one chart mark, as rows with inline outcome editing, in a card titled
    by the mark and the period."""
    dashboard_view = _view(view)
    drill_query = _drill_query(dashboard_view, request.GET)
    period, filters, key = drill_query.period, drill_query.filters, drill_query.mark
    drill_transactions = drill_rows(view, request.GET)
    label = queries.mark_label(dashboard_view.name, period, filters, key) or _("Transactions")
    judged = completeness.Tracking(
        queries.heeded(dashboard_view.name, filters).included()
    ).completeness(period)
    # A month's mark takes its month's qualifier, as its table row does; any other mark the period's.
    month = re.search(r"\d{4}-\d{2}", key)
    marked = judged.month(month[0]) if month else None
    qualifier = completeness.qualifier((marked or judged).state)
    sort = _sort(request.GET)
    # A header's link: this drill-down's query, with the sort it gives.
    base = [
        (name, value) for name, values in request.GET.lists() for value in values if name != "sort"
    ]
    columns = facets.sort_columns(sort, lambda picked: urlencode([*base, ("sort", picked)]))
    linked = queries.transactions_params(dashboard_view.name, period, filters, key)
    # The same Transactions on the Transactions page, which carries the view's period and filters for the sidebar's
    # links and names the mark for its breadcrumb back.
    all_url = (
        f"{reverse('transactions')}?"
        + urlencode(
            [
                *linked,
                (
                    "dashboard",
                    urlencode(_carried(dashboard_view.named_period(request.GET), True, filters)),
                ),
                ("view", dashboard_view.name),
                ("mark", key),
                *([("sort", sort)] if sort != DRILL_DEFAULT_SORT else []),
            ]
        )
        if linked and drill_transactions
        else ""
    )
    response = render(
        request,
        "dashboard/_drill_down.html",
        {
            "transactions": drill_transactions,
            "columns": columns,
            "drill_url": reverse(f"{dashboard_view.name}_transactions"),
            # What the mark counts: a Split Transaction's counted Parts only.
            "total": sum((transaction.counted for transaction in drill_transactions), Decimal(0)),  # type: ignore[attr-defined]
            # Named in the footnote when some Split here counts only some of its Parts.
            "split_counted": label
            if any(
                transaction.is_split and transaction.counted != transaction.amount  # type: ignore[attr-defined]
                for transaction in drill_transactions
            )
            else "",
            "all_url": all_url,
            **outcomes.picker(),
            "mark": key,
            # A Category's hue token, where the view's marks are Categories.
            "hue": hue(key) if dashboard_view.name == "spending" else "",
            "title": _("%(mark)s · %(period)s") % {"mark": label, "period": period.label},
            # The same qualifier as the tables', when the period isn't Complete.
            "qualifier": qualifier,
            # Without HTMX, saving an outcome goes back to the view rather than to this fragment.
            "next": f"{reverse(dashboard_view.name)}?period={period.token}{_filter_query(filters)}",
        },
    )
    count = len(drill_transactions)
    return announce(
        response,
        ngettext(
            "%(mark)s, %(period)s, %(count)d Transaction",
            "%(mark)s, %(period)s, %(count)d Transactions",
            count,
        )
        % {"mark": label, "period": period.label, "count": count},
    )
