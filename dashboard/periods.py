"""The dashboard's period: a Month, Quarter, Year, Last 12 months or Custom range, written in the URL as one
`period` token, such as "2026-09", "2026-Q3", "2026", "last12-2026-09" or "2026-09-10..2026-09-19"."""

import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, timedelta

from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pursegraph import figures

UNITS = [
    ("month", gettext_lazy("Month")),
    ("quarter", gettext_lazy("Quarter")),
    ("year", gettext_lazy("Year")),
    ("last12", gettext_lazy("Last 12 months")),
    ("custom", gettext_lazy("Custom range")),
]
UNIT_NAMES = tuple(unit for unit, _label in UNITS)


# The years a Period may cover: far enough from the calendar's ends for every Period it links to.
YEARS = range(1900, 3000)


def today() -> date:
    """Returns today's date in the local time zone."""
    return timezone.localdate()


def _month_start(year: int, month: int) -> date:
    """The first day of a month, with `month` allowed outside 1–12 to step across years."""
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    return date(year, month, 1)


def _quarter_of(day: date) -> int:
    return (day.month + 2) // 3


def _month_end(year: int, month: int) -> date:
    return _month_start(year, month + 1) - timedelta(days=1)


@dataclass(frozen=True, kw_only=True)
class UnitOption:
    """One option of the period selector: the `token` of the Period it switches to, its unit's `label`, and
    whether it is `selected`, the shown Period's unit."""

    token: str
    label: str
    selected: bool


@dataclass(frozen=True)
class Period:
    """A span of dates the dashboard shows: its unit (month, quarter, year or last 12 months), first day and last day."""

    unit: str
    start: date
    end: date

    @classmethod
    def month(cls, year: int, month: int) -> "Period":
        """Returns the Period for the calendar month of that year."""
        return cls("month", _month_start(year, month), _month_end(year, month))

    @classmethod
    def quarter(cls, year: int, quarter: int) -> "Period":
        """Returns the Period for that quarter (1 to 4) of the year."""
        first = _month_start(year, 3 * quarter - 2)
        return cls("quarter", first, _month_end(first.year, first.month + 2))

    @classmethod
    def year(cls, year: int) -> "Period":
        """Returns the Period for the calendar year."""
        return cls("year", date(year, 1, 1), date(year, 12, 31))

    @classmethod
    def last12(cls, year: int, month: int) -> "Period":
        """The 12 months ending with `month`."""
        first = _month_start(year, month - 11)
        return cls("last12", first, _month_end(year, month))

    @classmethod
    def default(cls) -> "Period":
        """The last complete month."""
        now = today()
        return cls.month(now.year, now.month - 1)

    @classmethod
    def last_12_months(cls) -> "Period":
        """The Category trends' default: the 12 months ending with the last complete one."""
        now = today()
        return cls.last12(now.year, now.month - 1)

    @classmethod
    def parse(cls, token: str, *, default: "Callable[[], Period] | None" = None) -> "Period":
        """The Period a `period` token names; the default (the last complete month, unless given) for anything
        else."""
        try:
            period = cls._read(token)
        except ValueError:
            period = None
        return period if period and period.in_bounds else (default or cls.default)()

    @classmethod
    def _read(cls, token: str) -> "Period | None":
        """Returns the Period a URL token names, or None when it names none."""
        if match := re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", token):
            return cls.month(int(match[1]), int(match[2]))
        if match := re.fullmatch(r"(\d{4})-Q([1-4])", token):
            return cls.quarter(int(match[1]), int(match[2]))
        if match := re.fullmatch(r"(\d{4})", token):
            return cls.year(int(match[1]))
        if match := re.fullmatch(r"last12-(\d{4})-(0[1-9]|1[0-2])", token):
            return cls.last12(int(match[1]), int(match[2]))
        if match := re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})", token):
            first, last = sorted([date.fromisoformat(match[1]), date.fromisoformat(match[2])])
            return cls("custom", first, last)
        return None

    @classmethod
    def custom(
        cls, start: str, end: str, *, default: "Callable[[], Period] | None" = None
    ) -> "Period":
        """A Custom range from two ISO dates, in either order; the default if either can't be read."""
        return cls.parse(f"{start}..{end}", default=default)

    @property
    def in_bounds(self) -> bool:
        """Within YEARS, so that its neighbours and its other units, which the period selector links to, exist too."""
        return self.start.year in YEARS and self.end.year in YEARS

    @classmethod
    def from_query(cls, params, *, default: "Callable[[], Period] | None" = None) -> "Period":
        """The Period in a request's query: `period`, or a Custom range's `from` and `to`."""
        if params.get("from") and params.get("to"):
            return cls.custom(params["from"], params["to"], default=default)
        return cls.parse(params.get("period", ""), default=default)

    @classmethod
    def named_in(cls, params) -> "Period | None":
        """The Period a request's query names, as `from_query` reads it; None when it names none it can read."""
        if params.get("from") and params.get("to"):
            token = f"{params['from']}..{params['to']}"
        else:
            token = params.get("period", "")
        try:
            period = cls._read(token)
        except ValueError:
            return None
        return period if period and period.in_bounds else None

    @property
    def token(self) -> str:
        """Returns the URL token that names this Period, which `_read` reads back."""
        if self.unit == "month":
            return f"{self.start:%Y-%m}"
        if self.unit == "quarter":
            return f"{self.start.year}-Q{_quarter_of(self.start)}"
        if self.unit == "year":
            return str(self.start.year)
        if self.unit == "last12":
            return f"last12-{self.end:%Y-%m}"
        return f"{self.start.isoformat()}..{self.end.isoformat()}"

    @classmethod
    def containing(cls, unit: str, day: date) -> "Period":
        """The Period of `unit` holding `day`: for Last 12 months, the 12 ending with its month, and for a Custom
        range, its month."""
        if unit == "quarter":
            return cls.quarter(day.year, _quarter_of(day))
        if unit == "year":
            return cls.year(day.year)
        if unit == "last12":
            return cls.last12(day.year, day.month)
        return cls.month(day.year, day.month)

    def as_unit(self, unit: str) -> "Period":
        """The Period of `unit` holding this one's last month, so switching units stays near the same dates."""
        if unit == "custom":
            return Period("custom", self.start, self.end)
        return Period.containing(unit, min(self.end, today()))

    def units(self, offered: "Collection[str]") -> list[UnitOption]:
        """The period selector's options, one for each of the `offered` units."""
        return [
            UnitOption(token=self.as_unit(unit).token, label=str(label), selected=unit == self.unit)
            for unit, label in UNITS
            if unit in offered
        ]

    def step(self, direction: int) -> "Period":
        """The Period one unit before (-1) or after (+1) this one."""
        if self.unit == "custom":
            length = self.end - self.start + timedelta(days=1)
            return Period("custom", self.start + direction * length, self.end + direction * length)
        months = {"month": 1, "quarter": 3, "year": 12, "last12": 1}[self.unit]
        start = _month_start(self.start.year, self.start.month + direction * months)
        end = _month_end(self.end.year, self.end.month + direction * months)
        return Period(self.unit, start, end)

    @property
    def months(self) -> "list[Period]":
        """The months this Period touches, each cut to it."""
        months = []
        day = self.start
        while day <= self.end:
            month = Period.month(day.year, day.month)
            months.append(Period("month", max(month.start, self.start), min(month.end, self.end)))
            day = month.end + timedelta(days=1)
        return months

    @property
    def previous(self) -> "Period":
        """Returns the Period one step before this one."""
        return self.step(-1)

    @property
    def next(self) -> "Period | None":
        """The Period after this one, unless it lies wholly in the future."""
        following = self.step(1)
        return following if following.start <= today() else None

    @property
    def label(self) -> str:
        """Returns the Period's name for display, such as its month, its quarter or its date range."""
        if self.unit == "month":
            return figures.month(self.start)
        if self.unit == "quarter":
            return _("Q%(quarter)s %(year)s") % {
                "quarter": _quarter_of(self.start),
                "year": self.start.year,
            }
        if self.unit == "year":
            return str(self.start.year)
        return figures.date_range(self.start, self.end)

    @property
    def compared_label(self) -> str:
        """How a comparison names this Period, the one before another of its unit: a month by its name alone, unless
        the year changed in between ("523,55 € less than September", "… than December 2025")."""
        following = self.step(1)
        if self.unit == "month" and following.start.year == self.start.year:
            return formats.date_format(self.start, "F")
        return self.label

    @property
    def so_far(self) -> date | None:
        """Today, while the Period is still running."""
        now = today()
        return now if self.start <= now <= self.end else None
