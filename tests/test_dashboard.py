import re
from datetime import date

import pytest
from django.conf import settings
from django.test import Client

from ledger.models import Account, Transaction
from members.models import Member

pytestmark = pytest.mark.django_db


def test_sidebar_links_to_import_and_review_queue(
    logged_in_client: Client, household: dict[str, Member]
) -> None:
    content = logged_in_client.get("/").content

    assert b'href="/import/"' in content
    assert b'href="/review/"' in content
    assert b"Review queue" in content


def test_sidebar_pages_render_in_the_shell(logged_in_client: Client) -> None:
    for url in ("/import/", "/review/"):
        response = logged_in_client.get(url)

        assert response.status_code == 200
        assert b"Pursegraph" in response.content


def test_htmx_and_echarts_are_vendored(logged_in_client: Client) -> None:
    account = Account.objects.create(name="Joint N26", bank="n26")
    Transaction.objects.create(account=account, date=date.today(), amount=-1, description="Bread")

    content = logged_in_client.get("/").content

    assert b"/static/vendor/htmx.min.js" in content
    assert b"/static/vendor/echarts.min.js" in content
    assert b"unpkg.com" not in content
    assert b"jsdelivr" not in content


# Every series type ECharts 5 has (`echarts/charts`); a `type:` in dashboard.js that is one of these draws a chart.
ECHARTS_SERIES = {
    *(
        "line",
        "bar",
        "pie",
        "scatter",
        "effectScatter",
        "radar",
        "tree",
        "treemap",
        "sunburst",
        "map",
        "graph",
    ),
    *(
        "gauge",
        "funnel",
        "parallel",
        "sankey",
        "boxplot",
        "candlestick",
        "heatmap",
        "pictorialBar",
        "themeRiver",
    ),
    *("lines", "custom"),
}


def test_the_echarts_recipe_registers_every_chart_the_dashboard_draws() -> None:
    types = set(
        re.findall(r"type: '(\w+)'", (settings.BASE_DIR / "static" / "dashboard.js").read_text())
    )
    charts = types & ECHARTS_SERIES
    recipe = (settings.BASE_DIR / "static" / "vendor" / "echarts.md").read_text()
    use = re.search(r"echarts\.use\(\[(.*?)\]\)", recipe, re.S)
    assert use

    assert "sankey" in charts
    assert {f"{chart[0].upper()}{chart[1:]}Chart" for chart in charts} <= set(
        use.group(1).split(", ")
    )
