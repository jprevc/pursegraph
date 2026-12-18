"""The Accounts board (docs/design/import.md): every Account's Coverage on one shared time axis, from the Household's
first covered day to today, with the stretch an import just added and the Gaps up to today."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

from django.utils.translation import gettext as _

from pursegraph import figures

from .coverage import ONE_DAY, DateRange, gaps

# A Gap's label shows only where its slot is wider than this share of the axis.
LABEL_FITS = 2.2


@dataclass(frozen=True)
class Tick:
    """A quarter on the axis: its month, or at January its year."""

    day: date
    label: str
    is_year: bool
    left: float


@dataclass(frozen=True)
class Axis:
    """From `start` to the end of `today`, placed as percentages of its width."""

    start: date
    today: date

    def at(self, day: date) -> float:
        """Where `day` falls, clamped to the axis: a Statement may not run past today."""
        span = (self.today + ONE_DAY - self.start).days
        return min(max((day - self.start).days / span * 100, 0), 100)

    def ticks(self) -> list[Tick]:
        """Returns a tick for the first day of each quarter after the start, up to today, labelled by month (by year for January)."""
        ticks = []
        year, month = self.start.year, self.start.month
        while (day := date(year, month, 1)) <= self.today:
            if day > self.start and month % 3 == 1:
                is_year = month == 1
                label = str(year) if is_year else figures.month_short(day, year=False)
                ticks.append(Tick(day, label, is_year, self.at(day)))
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return ticks


Kind = Literal["covered", "new", "gap"]


@dataclass(frozen=True)
class Stretch:
    """One stretch of an Account's track: covered days, the days this import added, or a Gap."""

    range: DateRange
    kind: Kind
    left: float
    width: float
    since_last_statement: bool = False

    @property
    def is_gap(self) -> bool:
        """Whether this stretch is a gap in coverage rather than covered time."""
        return self.kind == "gap"

    @property
    def label(self) -> str:
        """A Gap's months, when it is whole months ("Jul", "Jul–Aug"), else its length in days ("49 d")."""
        start, end = self.range.start, self.range.end
        whole_months = start.day == 1 and (end + ONE_DAY).day == 1
        if self.since_last_statement or not whole_months:
            return _("%(days)s d") % {"days": self.range.days}
        first = figures.month_short(start, year=False)
        if (start.year, start.month) == (end.year, end.month):
            return first
        return f"{first}–{figures.month_short(end, year=False)}"

    @property
    def said(self) -> str:
        """The stretch in words, for the screen-reader timeline and the captions."""
        period = figures.date_range(self.range.start, self.range.end)
        if self.kind == "covered":
            return _("Covered %(period)s") % {"period": period}
        if self.kind == "new":
            return _("Covered by this import %(period)s") % {"period": period}
        if self.since_last_statement:
            return _("Gap %(period)s, since the last Statement") % {"period": period}
        return _("Gap %(period)s") % {"period": period}

    @property
    def label_fits(self) -> bool:
        """Whether the stretch is wide enough to show its label."""
        return self.width > LABEL_FITS


def track(axis: Axis, ranges: list[DateRange], *, before: list[DateRange]) -> list[Stretch]:
    """An Account's Coverage `ranges` from their first day to today: what was covered `before` this import, what it
    added, and the Gaps, the last of them since the last Statement."""
    covered = [
        (DateRange(start, end), kind)
        for date_range in ranges
        for start, end, kind in _split(date_range, before)
    ]
    missing = gaps(ranges, until=axis.today)
    stretches = [
        _place(axis, date_range, kind)
        for date_range, kind in sorted(
            [*covered, *((gap, "gap") for gap in missing)], key=lambda entry: entry[0].start
        )
    ]
    if stretches and stretches[-1].is_gap and stretches[-1].range.end == axis.today:
        last = stretches[-1]
        stretches[-1] = Stretch(last.range, "gap", last.left, last.width, since_last_statement=True)
    return stretches


def _split(covered: DateRange, before: list[DateRange]) -> list[tuple[date, date, Kind]]:
    """`covered` as runs of days covered `before` and days new since."""
    runs: list[tuple[date, date, Kind]] = []
    day = covered.start
    while day <= covered.end:
        kind: Kind = "covered" if any(day in date_range for date_range in before) else "new"
        if runs and runs[-1][2] == kind:
            runs[-1] = (runs[-1][0], day, kind)
        else:
            runs.append((day, day, kind))
        day += ONE_DAY
    return runs


def _place(axis: Axis, date_range: DateRange, kind: Kind) -> Stretch:
    left = axis.at(date_range.start)
    return Stretch(date_range, kind, left, axis.at(date_range.end + ONE_DAY) - left)
