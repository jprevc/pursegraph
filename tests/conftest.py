import html
import json
import queue
import re
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from django.http import HttpResponse
from django.test import Client
from pytest_django.fixtures import Settings

from ledger import api_tokens
from ledger.models import Account, Subcategory, Transaction, Webhook
from members.models import Member

if TYPE_CHECKING:
    # The response the test client returns: an HttpResponse with the `client`, `context`, `templates` and other
    # attributes the client adds, which django-stubs only exposes under this private name.
    from django.test.client import _MonkeyPatchedWSGIResponse as Response
else:
    Response = HttpResponse

# What a test passes the client as a request's query or form fields.
Params = Mapping[str, str | int | Sequence[str | int]]


def request_params(**fields: str | int | Sequence[str | int]) -> Params:
    """Request fields for the test client, which only accepts a mix of text and numbers when it is told their type."""
    return fields


# A parsed JSON object: its shape is whatever the page or request carried, which `json.loads` itself types as Any.
JsonObject = dict[str, Any]

USERNAME = "ana"
PASSWORD = "correct horse battery"
# What follows an amount on a page: a no-break space and the euro sign, as in "1.234,56\u00a0€".
EUR = "\u00a0€"


def log_in(client: Client, username: str = USERNAME, password: str = PASSWORD) -> Response:
    return client.post("/login/", {"username": username, "password": password})


@pytest.fixture
def member(django_user_model: type[Member]) -> Member:
    return django_user_model.objects.create_user(username=USERNAME, password=PASSWORD)


@pytest.fixture
def logged_in_client(client: Client, member: Member) -> Client:
    client.force_login(member)
    return client


@pytest.fixture(autouse=True)
def statement_files(settings: Settings, tmp_path: Path) -> Path:
    """Stored Statement files go to a per-test directory."""
    settings.MEDIA_ROOT = tmp_path / "statement-files"
    return settings.MEDIA_ROOT


def page_text(page: str) -> str:
    """A page's words as a Member reads them: tags dropped, entities and runs of whitespace undone."""
    return re.sub(r"[ \t\n\r]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page))).strip()


def disabled_reason(page: str, label: str) -> str | None:
    """The reason a disabled button reading `label` gives, as a screen reader is told it through its
    `aria-describedby`; None when no such button is disabled with a reason."""
    for attrs, text in re.findall(r"<button([^>]*)>(.*?)</button>", page, re.S):
        described = re.search(r'aria-describedby="([^"]+)"', attrs)
        if re.search(r"\sdisabled(\s|$)", attrs) and described and page_text(text) == label:
            reason = re.search(rf'<p class="reason" id="{described[1]}">(.*?)</p>', page, re.S)
            return page_text(reason[1]) if reason else None
    return None


def board_row(page: str, account: str) -> str:
    """The words of the Accounts board's row of the Account named `account`, with what an import added to it."""
    for row in page.split('<div class="board-row"')[1:]:
        if f"<h3>{html.escape(account)}</h3>" in row:
            return page_text(row.split(">", 1)[1])
    raise AssertionError(f"no row for {account!r}")


def outcome_shown(page: str, description: str) -> str:
    """The outcome the Transaction row whose description is `description` shows, as "Category → Subcategory",
    "Transfer" or "Awaiting review": the text of the shared row, or the option selected in the Review queue's."""
    row = re.search(
        rf"<tr[^>]*>(?:(?!</tr>).)*>{re.escape(description)}<(?:(?!</tr>).)*</tr>", page, re.S
    )
    assert row, f"no row for {description!r}"
    if label := re.search(
        r'<span class="oc-label">(.*?)(?:<span class="cap"[ >]|</span>\s*<form)', row[0], re.S
    ):
        words = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", label[1])).split())
        return words.replace(" › ", " → ")
    group = None
    for match in re.finditer(
        r'<optgroup label="([^"]*)">|<option value="[^"]*"( selected)?>([^<]*)</option>', row[0]
    ):
        if match[1] is not None:
            group = match[1]
        elif match[2]:
            return f"{group} → {match[3]}" if group and match[3] != "Transfer" else match[3]
    raise AssertionError(f"nothing selected for {description!r}")


def group_caption(page: str, description: str) -> str:
    """The caption under the Review queue's group described `description`: its suggestion ("Food › Groceries · 62 %
    sure"), "No suggestion" or "Transfer · other side unknown"."""
    group = re.search(
        rf'<span class="g-desc">{re.escape(html.escape(description))}[ <].*?<span class="g-sub">(.*?)</span>\s*</button>',
        page,
        re.S,
    )
    assert group, f"no group for {description!r}"
    return re.sub(r"[ \n\t]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", group[1]))).strip()


@pytest.fixture
def admin_client(django_user_model: type[Member]) -> Client:
    """A client of its own, so a test can act as a Member and as an admin side by side."""
    client = Client()
    client.force_login(
        django_user_model.objects.create_user(username="bor", password=PASSWORD, is_admin=True)
    )
    return client


@pytest.fixture
def connected() -> None:
    """A Categorizer is connected (CONTEXT.md), so Ask again can run."""
    api_tokens.create("Qwen on the NAS", None)


def transaction_id(description: str) -> int:
    return Transaction.objects.get(description=description).pk


def subcategory_id(category: str, name: str) -> int:
    return Subcategory.objects.get(category__name=category, name=name).pk


def review_queue_count(page: str) -> int:
    """The count the badge on "Review queue" shows, hidden at 0."""
    count = re.search(r'<span class="badge review-count"[^>]*>(\d+)<span class="sr">', page)
    assert count, "no Review queue count"
    return int(count[1])


def make_account(
    name: str, bank: str, owner: Member | None = None, ibans: Sequence[str] = ()
) -> Account:
    account = Account.objects.create(name=name, bank=bank)
    if owner:
        account.owners.add(owner)
    for iban in ibans:
        account.ibans.create(iban=iban)
    return account


def assert_nothing_stored(client: Client, statement_files: Path) -> None:
    assert "No Accounts yet" in client.get("/import/").content.decode()
    assert "No Transactions yet" in client.get("/transactions/").content.decode()
    assert not list(statement_files.rglob("*.*"))


@pytest.fixture
def household(member: Member, django_user_model: type[Member]) -> dict[str, Member]:
    """Two Members, Ana and Marko, each with an Account of their own and a joint one, over August to October 2026.

    September 2026: money in 3550.00 (two salaries, interest and 45.00 awaiting review), money out 262.30
    (Food 180.00, Shopping 70.00 after a 30.00 Refund, 12.30 awaiting review), and a Transfer into the joint
    Account, which counts as neither."""
    marko = django_user_model.objects.create_user(username="marko", password=PASSWORD)
    anas = make_account("Ana's Sparkasse", "sparkasse_si", member)
    markos = make_account("Marko's N26", "n26", marko)
    joint = make_account("Joint Revolut", "revolut", member)
    joint.owners.add(marko)
    groceries = Subcategory.objects.get(category__name="Food", name="Groceries")
    restaurants = Subcategory.objects.get(category__name="Food", name="Restaurants & cafés")
    shopping = Subcategory.objects.get(category__name="Shopping", name="Other")
    salary = Subcategory.objects.get(category__name="Income", name="Salary")
    interest = Subcategory.objects.get(category__name="Income", name="Interest")
    seeded_transactions = [
        (anas, date(2026, 8, 31), "-999.00", "August groceries", groceries, False),
        (markos, date(2026, 8, 15), "1500.00", "Marko's August salary", salary, False),
        (anas, date(2026, 9, 1), "-80.00", "Mercator", groceries, False),
        (anas, date(2026, 9, 9), "-100.00", "Shoe shop", shopping, False),
        (anas, date(2026, 9, 12), "30.00", "Shoe shop refund", shopping, False),
        (anas, date(2026, 9, 15), "2000.00", "Ana's salary", salary, False),
        (anas, date(2026, 9, 20), "-500.00", "To Joint Revolut", None, True),
        (joint, date(2026, 9, 20), "500.00", "From Ana's Sparkasse", None, True),
        (anas, date(2026, 9, 25), "-12.30", "Unknown shop", None, False),
        (anas, date(2026, 9, 26), "45.00", "Unknown payment in", None, False),
        (joint, date(2026, 9, 21), "-60.00", "Spar", groceries, False),
        (markos, date(2026, 9, 15), "1500.00", "Marko's salary", salary, False),
        (markos, date(2026, 9, 18), "-40.00", "Gostilna", restaurants, False),
        (markos, date(2026, 9, 30), "5.00", "Interest", interest, False),
        (anas, date(2026, 10, 1), "-777.00", "October groceries", groceries, False),
    ]
    for account, day, amount, description, outcome, is_transfer in seeded_transactions:
        Transaction.objects.create(
            account=account,
            date=day,
            amount=amount,
            description=description,
            subcategory=outcome,
            is_transfer=is_transfer,
            source="manual" if outcome or is_transfer else "",
        )
    return {"ana": member, "marko": marko}


def view_table(page: str) -> list[list[str]]:
    """A dashboard view's table: each clickable row as [label, *amounts], in the order shown, as words."""
    return [
        [
            re.sub(r"[ \n]+", " ", html.unescape(re.sub(r"<[^>]+>", "", cell))).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        ]
        for row in re.findall(r'<tr class="mark"[^>]*>(.*?)</tr>', page, re.S)
    ]


def view_chart(page: str, view: str) -> JsonObject:
    """The JSON a dashboard view's chart is drawn from."""
    data = re.search(rf'<script id="{view}-data" type="application/json">(.*?)</script>', page)
    assert data, "no chart data"
    return json.loads(data[1])


def transaction_rows(page: str) -> list[tuple[str, str, str, str]]:
    """Each Transaction row a page lists, as (date, Account, description, amount), in the order shown."""

    def cell(name: str, row: str) -> str:
        found = re.search(rf'class="{name}">([^<]*)<', row)
        assert found, f"no {name} in {row}"
        return html.unescape(found[1])

    return [
        (cell("c-date fig", row), cell("pill", row), cell("desc", row), cell("num amt", row))
        for row in re.findall(r'<tr id="transaction-\d+" class="txn".*?</tr>', page, re.S)
    ]


def drill_rows(client: Client, url: str, params: Params) -> list[str]:
    """The descriptions of the Transactions a drill-down lists."""
    return [
        description
        for _date, _account, description, _amount in transaction_rows(
            client.get(url, params).content.decode()
        )
    ]


class Receiver:
    """A local HTTP server that records each POST it gets and answers `status`, after `delay` seconds."""

    def __init__(self) -> None:
        self.received: queue.Queue = queue.Queue()
        self.status = 204
        self.delay = 0.0
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                receiver.received.put(
                    {"path": self.path, "headers": dict(self.headers), "body": json.loads(body)}
                )
                time.sleep(receiver.delay)
                try:
                    self.send_response(receiver.status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except OSError:
                    pass  # Pursegraph stopped waiting.

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, path: str = "/api/webhook/s3cret") -> str:
        return f"http://127.0.0.1:{self.server.server_port}{path}"

    def calls(self) -> list[JsonObject]:
        """What it has received so far, once every delivery Pursegraph started has finished."""
        finish_deliveries()
        calls = []
        while not self.received.empty():
            calls.append(self.received.get())
        return calls


def finish_deliveries() -> None:
    for thread in threading.enumerate():
        if thread.name.startswith("webhook-"):
            thread.join(timeout=10)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    receiver = Receiver()
    yield receiver
    receiver.server.shutdown()
    receiver.server.server_close()


@pytest.fixture
def two_webhooks(receiver: Receiver) -> None:
    """Two Webhooks, at the receiver's /ha and /nas."""
    Webhook.objects.create(name="Home Assistant", url=receiver.url("/ha"))
    Webhook.objects.create(name="NAS", url=receiver.url("/nas"))


def deliveries(receiver: Receiver) -> list[tuple[str, int]]:
    """Each delivery received, as (path, waiting)."""
    return sorted((call["path"], call["body"]["waiting"]) for call in receiver.calls())


@pytest.fixture
def otp_pdf_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The uploaded "PDF" is the OTP fixture's layout text; without layout mode, its columns run together."""

    def extract_text(content: bytes, layout: bool = False) -> str:
        text = content.decode()
        return text if layout else "\n".join(" ".join(line.split()) for line in text.splitlines())

    monkeypatch.setattr("ledger.parsers.pdf_text.extract_text", extract_text)
