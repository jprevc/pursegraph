import json
import re
from datetime import UTC, datetime, timedelta
from html import unescape

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.test import Client
from django.utils import timezone
from pytest_django.fixtures import Settings

from members.models import Member
from tests.conftest import (
    PASSWORD,
    Response,
    disabled_reason,
    log_in,
    make_account,
    page_text,
    view_table,
)

pytestmark = pytest.mark.django_db

NEW_PASSWORD = "plum orchard lantern"


@pytest.fixture
def admin(django_user_model: type[Member]) -> Member:
    return django_user_model.objects.create_user(username="boris", password=PASSWORD, is_admin=True)


@pytest.fixture
def admin_client(admin: Member) -> Client:
    """A client of its own, so tests can also use `client` for another visitor."""
    client = Client()
    client.force_login(admin)
    return client


def member_named(username: str) -> Member:
    return get_user_model().objects.get(username=username)


def link_in(response: Response) -> str:
    """The one-time link shown on the page, as a path."""
    [url] = re.findall(r'http://testserver(/set-password/[^"<\s]+)', response.content.decode())
    return url


def create_member(
    admin_client: Client, username: str = "cene", name: str = "Cene Novak"
) -> Response:
    return admin_client.post("/members/new/", {"name": name, "username": username})


def set_password(link: str, password: str = NEW_PASSWORD) -> Response:
    """Follow a one-time link as an anonymous visitor and set a password through it."""
    visitor = Client()
    form = visitor.get(link, follow=True)
    if b'name="new_password1"' not in form.content:
        return form
    return visitor.post(
        form.redirect_chain[-1][0], {"new_password1": password, "new_password2": password}
    )


# Creating Members and invite links


def test_admin_creates_a_member_and_gets_an_invite_link(admin_client: Client) -> None:
    response = create_member(admin_client)

    assert response.status_code == 200
    assert "Cene Novak" in response.content.decode()
    assert link_in(response)
    member = member_named("cene")
    assert member.get_full_name() == "Cene Novak"
    assert not member.has_usable_password()
    assert not member.is_admin


def test_new_member_sets_their_password_through_the_invite_and_logs_in(
    client: Client, admin_client: Client
) -> None:
    link = link_in(create_member(admin_client))

    response = set_password(link)

    assert response.status_code == 302
    assert response["Location"] == "/login/"
    assert log_in(client, "cene", NEW_PASSWORD)["Location"] == "/"


def test_invite_link_is_unusable_after_use(admin_client: Client) -> None:
    link = link_in(create_member(admin_client))
    set_password(link)

    response = set_password(link, "another fine password")

    assert b"no longer valid" in response.content
    assert member_named("cene").check_password(NEW_PASSWORD)


def later(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """Move the one-time links' clock forward."""
    monkeypatch.setattr(PasswordResetTokenGenerator, "_now", lambda self: datetime.now() + delta)


def test_invite_link_is_valid_for_7_days(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = link_in(create_member(admin_client))

    later(monkeypatch, timedelta(days=6, hours=23))
    assert b'name="new_password1"' in Client().get(link, follow=True).content

    later(monkeypatch, timedelta(days=7, hours=1))
    response = set_password(link)
    assert b"no longer valid" in response.content
    assert not member_named("cene").has_usable_password()


def test_invite_link_with_a_tampered_token_is_refused(admin_client: Client) -> None:
    link = link_in(create_member(admin_client))

    response = set_password(link[:-3] + "xyz/")

    assert b"no longer valid" in response.content


def test_set_password_page_needs_no_login() -> None:
    assert Client().get("/set-password/MQ/abc/").status_code == 200


def test_set_password_enforces_the_password_rules(admin_client: Client) -> None:
    link = link_in(create_member(admin_client))

    response = set_password(link, "123")

    assert response.status_code == 200
    assert not member_named("cene").has_usable_password()


def test_username_must_be_unique(admin_client: Client, member: Member) -> None:
    response = create_member(admin_client, username=member.username)

    assert response.status_code == 200
    assert b"already exists" in response.content
    assert get_user_model().objects.count() == 2


# Password-reset links


def test_admin_generates_a_password_reset_link(
    client: Client, admin_client: Client, member: Member
) -> None:
    response = admin_client.post(f"/members/{member.pk}/reset-link/")

    assert response.status_code == 200
    set_password(link_in(response))
    assert log_in(client, member.username, NEW_PASSWORD)["Location"] == "/"


def test_reset_link_is_unusable_after_use(admin_client: Client, member: Member) -> None:
    link = link_in(admin_client.post(f"/members/{member.pk}/reset-link/"))
    set_password(link)

    assert b"no longer valid" in set_password(link, "another fine password").content


def test_reset_link_clears_a_failed_login_lockout(
    client: Client, admin_client: Client, member: Member, settings: Settings
) -> None:
    for _ in range(settings.AXES_FAILURE_LIMIT):
        log_in(client, password="wrong")
    link = link_in(admin_client.post(f"/members/{member.pk}/reset-link/"))

    set_password(link)

    assert log_in(client, member.username, NEW_PASSWORD).status_code == 302


# Deactivating Members and the admin flag


def test_admin_deactivates_a_member(admin_client: Client, member: Member) -> None:
    response = admin_client.post(f"/members/{member.pk}/active/", {"active": "0"})

    assert response.status_code == 302
    assert response["Location"] == "/members/"
    member.refresh_from_db()
    assert not member.is_active


def test_deactivated_member_cannot_log_in(
    client: Client, admin_client: Client, member: Member
) -> None:
    admin_client.post(f"/members/{member.pk}/active/", {"active": "0"})

    log_in(client)

    assert client.get("/").status_code == 302


def test_deactivating_ends_the_members_session(
    logged_in_client: Client, admin_client: Client, member: Member
) -> None:
    admin_client.post(f"/members/{member.pk}/active/", {"active": "0"})

    assert logged_in_client.get("/").status_code == 302


def test_deactivated_member_stays_on_their_accounts(admin_client: Client, member: Member) -> None:
    from ledger.models import Account, Bank

    account = Account.objects.create(name="Ana's Revolut", bank=Bank.REVOLUT)
    account.owners.add(member)

    admin_client.post(f"/members/{member.pk}/active/", {"active": "0"})

    assert list(account.owners.all()) == [member]


def test_deactivated_members_links_do_not_work(admin_client: Client, member: Member) -> None:
    link = link_in(admin_client.post(f"/members/{member.pk}/reset-link/"))
    admin_client.post(f"/members/{member.pk}/active/", {"active": "0"})

    assert b"no longer valid" in set_password(link).content


def test_admin_reactivates_a_member(admin_client: Client, member: Member) -> None:
    member.is_active = False
    member.save()

    admin_client.post(f"/members/{member.pk}/active/", {"active": "1"})

    member.refresh_from_db()
    assert member.is_active


def test_members_are_never_deleted(admin_client: Client, member: Member) -> None:
    assert admin_client.post(f"/members/{member.pk}/delete/").status_code == 404
    assert admin_client.delete(f"/members/{member.pk}/active/").status_code == 405


def test_admin_grants_and_removes_the_admin_flag(admin_client: Client, member: Member) -> None:
    admin_client.post(f"/members/{member.pk}/admin/", {"admin": "1"})
    member.refresh_from_db()
    assert member.is_admin

    admin_client.post(f"/members/{member.pk}/admin/", {"admin": "0"})
    member.refresh_from_db()
    assert not member.is_admin


def test_deactivating_the_last_active_admin_is_refused(admin_client: Client, admin: Member) -> None:
    response = admin_client.post(f"/members/{admin.pk}/active/", {"active": "0"}, follow=True)

    assert b"last active admin" in response.content
    admin.refresh_from_db()
    assert admin.is_active


def test_demoting_the_last_active_admin_is_refused(
    admin_client: Client, admin: Member, member: Member
) -> None:
    response = admin_client.post(f"/members/{admin.pk}/admin/", {"admin": "0"}, follow=True)

    assert b"last active admin" in response.content
    admin.refresh_from_db()
    assert admin.is_admin


def test_an_inactive_admin_does_not_count_as_another_active_admin(
    admin_client: Client, admin: Member, django_user_model: type[Member]
) -> None:
    django_user_model.objects.create_user(username="dora", is_admin=True, is_active=False)

    admin_client.post(f"/members/{admin.pk}/admin/", {"admin": "0"})

    admin.refresh_from_db()
    assert admin.is_admin


def test_an_admin_can_step_down_when_another_admin_is_active(
    admin_client: Client, admin: Member, member: Member
) -> None:
    member.is_admin = True
    member.save()

    admin_client.post(f"/members/{admin.pk}/admin/", {"admin": "0"})

    admin.refresh_from_db()
    assert not admin.is_admin


# The Members page and access


def test_members_page_lists_members(admin_client: Client, member: Member) -> None:
    page = admin_client.get("/members/").content.decode()

    assert "boris" in page
    assert "ana" in page


def test_sidebar_links_to_members_for_admins_only(
    admin_client: Client, logged_in_client: Client
) -> None:
    assert b'href="/members/"' in admin_client.get("/").content
    assert b'href="/members/"' not in logged_in_client.get("/").content


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/members/"),
        ("get", "/members/new/"),
        ("post", "/members/new/"),
        ("post", "/members/{pk}/reset-link/"),
        ("post", "/members/{pk}/active/"),
        ("post", "/members/{pk}/admin/"),
        ("get", "/members/{pk}/rename/"),
        ("post", "/members/{pk}/rename/"),
    ],
)
def test_admin_pages_are_forbidden_to_non_admins(
    logged_in_client: Client, member: Member, method: str, path: str
) -> None:
    response = getattr(logged_in_client, method)(
        path.format(pk=member.pk), {"active": "0", "admin": "1", "name": "Luka Horvat"}
    )

    assert response.status_code == 403
    member.refresh_from_db()
    assert member.is_active
    assert not member.is_admin
    assert member.get_full_name() == ""


# The Members page grouped by role, its confirms and the link dialog (docs/design/admin.md)

HTMX = {"HX-Request": "true"}


def prose(html: str) -> str:
    """Text as it reads: tags dropped without spacing words apart, runs of whitespace undone."""
    return " ".join(unescape(re.sub(r"<[^>]+>", "", html)).split())


def groups(client: Client) -> dict[str, list[str]]:
    """Each role card's heading and its rows as they read (without the avatar's initial)."""
    page = re.sub(
        r'<span class="avatar"[^>]*>.</span>', "", client.get("/members/").content.decode()
    )
    return {
        prose(heading): [
            prose(row) for row in re.findall(r'<li class="member-row".*?</li>', body, re.S)
        ]
        for heading, body in re.findall(
            r'<section class="panel role".*?<h2[^>]*>(.*?)</h2>(.*?)</section>', page, re.S
        )
    }


def test_members_are_grouped_by_role(
    admin_client: Client, admin: Member, member: Member, django_user_model: type[Member]
) -> None:
    django_user_model.objects.create_user(username="rok", first_name="Rok Novak", is_active=False)

    shown = groups(admin_client)

    assert list(shown) == ["Admins · 1", "Members · 1", "Deactivated · 1"]
    assert shown["Admins · 1"][0].startswith(
        "boris You boris · no Accounts of their own Make Member Rename Reset link Deactivate"
    )
    assert shown["Members · 1"][0].startswith(
        "ana ana · no Accounts of their own Make admin Rename Reset link Deactivate"
    )
    assert shown["Deactivated · 1"][0].startswith(
        "Rok Novak rok · no Accounts of their own Rename Reactivate"
    )


def test_a_row_names_the_accounts_its_member_owns(admin_client: Client, member: Member) -> None:
    make_account("Revolut", "revolut", owner=member)
    make_account("Joint", "sparkasse", owner=member)

    assert groups(admin_client)["Members · 1"][0].startswith("ana ana · Joint, Revolut")


def test_the_last_active_admin_says_why_they_cant_step_down(
    admin_client: Client, admin: Member, member: Member
) -> None:
    page = admin_client.get("/members/").content.decode()
    [row] = groups(admin_client)["Admins · 1"]

    reason = "You are the only active admin. Make someone else an admin first."
    assert disabled_reason(page, "Make Member") == reason
    assert disabled_reason(page, "Deactivate") == reason
    assert row.endswith(f"Make Member Rename Reset link Deactivate {reason}")


def test_with_two_active_admins_either_can_step_down(
    admin_client: Client, admin: Member, member: Member
) -> None:
    member.is_admin = True
    member.save()
    page = admin_client.get("/members/").content.decode()

    assert disabled_reason(page, "Make Member") is None
    assert disabled_reason(page, "Deactivate") is None
    assert "only active admin" not in page
    assert all(
        row.endswith("Make Member Rename Reset link Deactivate")
        for row in groups(admin_client)["Admins · 2"]
    )


def test_an_unused_invite_shows_on_its_row(
    admin_client: Client, django_user_model: type[Member]
) -> None:
    create_member(admin_client)
    get_user_model().objects.filter(username="cene").update(
        date_joined=datetime(2026, 10, 18, 9, tzinfo=UTC)
    )

    row = groups(admin_client)["Members · 1"][0]

    assert "Hasn't set a password · invited 18 Oct" in row
    assert "New invite link" in row


def test_making_an_admin_is_confirmed_inline(admin_client: Client, member: Member) -> None:
    member.first_name = "Vera Novak"
    member.save()

    confirm = prose(admin_client.get(f"/members/{member.pk}/admin/", headers=HTMX).content.decode())

    assert confirm == (
        "Make Vera Novak an admin? Admins manage Members, Accounts, Categories, API tokens and Webhooks, and can "
        "remove another admin's rights. Cancel Make admin"
    )
    member.refresh_from_db()
    assert not member.is_admin


def test_deactivating_is_confirmed_inline_with_what_stays(
    admin_client: Client, member: Member
) -> None:
    member.first_name = "Luka Novak"
    member.save()
    make_account("Revolut", "revolut", owner=member)
    make_account("Joint", "sparkasse", owner=member)

    confirm = prose(
        admin_client.get(f"/members/{member.pk}/active/", headers=HTMX).content.decode()
    )

    assert confirm.startswith(
        "Deactivate Luka Novak? Luka Novak is logged out at once and can't log in. Their 2 Accounts, Statements and "
        "Transactions stay. You can reactivate them later."
    )


def test_a_step_on_the_members_page_swaps_the_groups_and_says_what_happened(
    admin_client: Client, member: Member
) -> None:
    response = admin_client.post(f"/members/{member.pk}/admin/", {"admin": "1"}, headers=HTMX)

    assert json.loads(response["HX-Trigger"])["announce"] == "ana is now an admin."
    assert 'id="roles"' in response.content.decode()


def test_the_link_dialog_says_until_when_it_works(
    admin_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 10, 20, 13, 5, tzinfo=UTC))

    text = prose(create_member(admin_client).content.decode())

    assert "Invite link for Cene Novak" in text
    assert (
        "Give this link to Cene Novak. They choose their own password through it, then log in as cene."
        in text
    )
    assert (
        "Shown only now. Once you close this you can't see it again; make a new one from Members if it's lost."
        in text
    )
    assert "Works once, until Tuesday 27 October 2026 at 14:05." in text


def test_the_page_says_admins_manage_api_tokens_and_webhooks(admin_client: Client) -> None:
    text = page_text(admin_client.get("/members/").content.decode())

    assert "Admins also manage Members, Accounts, Categories, API tokens and Webhooks." in text
    assert (
        "Manage Members, Accounts, Categories, API tokens and Webhooks, and do everything" in text
    )
    assert "Categorizers" not in text


# Renaming a Member (docs/design/admin.md)


def rename(
    client: Client,
    member: Member,
    name: str,
    headers: dict[str, str] | None = None,
    follow: bool = False,
) -> Response:
    return client.post(
        f"/members/{member.pk}/rename/", {"name": name}, headers=headers, follow=follow
    )


def test_admin_renames_a_member(admin_client: Client, member: Member) -> None:
    member.first_name = "Luka Novak"
    member.save()

    response = rename(admin_client, member, "Luka Horvat", follow=True)

    assert response.redirect_chain[-1][0] == "/members/"
    assert "Luka Novak is now Luka Horvat." in prose(response.content.decode())
    member.refresh_from_db()
    assert member.get_full_name() == "Luka Horvat"
    assert member.get_username() == "ana"


def test_renaming_with_htmx_closes_the_dialog_swaps_the_groups_and_says_so(
    admin_client: Client, member: Member
) -> None:
    response = rename(admin_client, member, "Luka Horvat", headers=HTMX)

    assert json.loads(response["HX-Trigger"])["announce"] == "ana is now Luka Horvat."
    html = response.content.decode()
    assert "<dialog" not in html
    assert 'id="roles" class="roles" hx-swap-oob="true"' in html
    assert "Luka Horvat" in html


def test_saving_an_unchanged_name_closes_the_dialog_and_says_nothing(
    admin_client: Client, member: Member
) -> None:
    member.first_name = "Luka Novak"
    member.save()

    swapped = rename(admin_client, member, "  Luka Novak ", headers=HTMX)
    redirected = rename(admin_client, member, "Luka Novak", follow=True)

    assert "announce" not in swapped.get("HX-Trigger", "")
    assert "<dialog" not in swapped.content.decode()
    assert redirected.redirect_chain[-1][0] == "/members/"
    assert "is now" not in prose(redirected.content.decode())


@pytest.mark.parametrize("name", ["", "   ", "x" * 151])
def test_a_name_that_is_empty_or_too_long_is_refused_in_the_dialog(
    admin_client: Client, member: Member, name: str
) -> None:
    member.first_name = "Luka Novak"
    member.save()

    response = rename(admin_client, member, name, headers=HTMX)

    dialog = response.content.decode()
    assert "<dialog" in dialog
    assert 'aria-invalid="true"' in dialog
    assert "announce" not in response.get("HX-Trigger", "")
    member.refresh_from_db()
    assert member.get_full_name() == "Luka Novak"


def test_two_members_can_share_a_name(admin_client: Client, admin: Member, member: Member) -> None:
    admin.first_name = "Luka Novak"
    admin.save()

    rename(admin_client, member, "Luka Novak")

    member.refresh_from_db()
    assert member.get_full_name() == "Luka Novak"


def test_the_rename_dialog_offers_the_current_name(admin_client: Client, member: Member) -> None:
    member.first_name = "Luka Novak"
    member.save()

    swapped = admin_client.get(f"/members/{member.pk}/rename/", headers=HTMX).content.decode()
    page = admin_client.get(f"/members/{member.pk}/rename/").content.decode()

    assert prose(swapped) == (
        "Rename Luka Novak Name As the Dashboard shows it, e.g. in Per Member. Cancel Save"
    )
    assert 'name="name" value="Luka Novak"' in swapped
    assert re.search(r"<dialog [^>]*open>", page)
    assert 'id="roles"' in page


def test_admin_renames_themselves_and_a_deactivated_member(
    admin_client: Client, admin: Member, member: Member
) -> None:
    member.is_active = False
    member.save()

    rename(admin_client, admin, "Boris Kos")
    rename(admin_client, member, "Ana Novak")

    shown = groups(admin_client)
    assert shown["Admins · 1"][0].startswith("Boris Kos You boris")
    assert shown["Deactivated · 1"][0].startswith("Ana Novak ana")


def test_the_new_name_shows_in_per_member(
    admin_client: Client, household: dict[str, Member]
) -> None:
    rename(admin_client, household["marko"], "Marko Horvat")

    page = admin_client.get("/per-member/", {"period": "2026-09"}).content.decode()

    assert [row[0] for row in view_table(page)] == ["ana", "Marko Horvat", "Joint"]


def test_the_name_is_saved_without_surrounding_whitespace(
    admin_client: Client, member: Member
) -> None:
    rename(admin_client, member, "  Luka Horvat ")

    member.refresh_from_db()
    assert member.get_full_name() == "Luka Horvat"


def test_renaming_a_member_with_a_last_name_replaces_the_whole_name(
    admin_client: Client, member: Member
) -> None:
    # Made outside the app, such as with createsuperuser: the app itself never splits names.
    member.first_name, member.last_name = "Bor", "Novak"
    member.save()

    dialog = admin_client.get(f"/members/{member.pk}/rename/", headers=HTMX).content.decode()
    unchanged = rename(admin_client, member, "Bor Novak", headers=HTMX)
    rename(admin_client, member, "Bor Kos")

    assert 'name="name" value="Bor Novak"' in dialog
    assert "announce" not in unchanged.get("HX-Trigger", "")
    member.refresh_from_db()
    assert member.get_full_name() == "Bor Kos"


def test_the_shell_shows_the_members_name_or_their_username(
    admin_client: Client, admin: Member
) -> None:
    def account(page: str) -> tuple[str, str]:
        """The sidebar's account button and the More sheet's heading above Log out."""
        [button] = re.findall(r'<button class="account".*?</button>', page, re.S)
        [heading] = re.findall(r'<p class="sheet-h">([^<]*·[^<]*)</p>', page)
        return button, prose(heading)

    unnamed = account(admin_client.get("/members/").content.decode())
    admin.first_name = "Vera Novak"
    admin.save()
    named = account(admin_client.get("/members/").content.decode())

    assert re.search(r">B</span>\s*<span class=\"who\">boris<small>Admin", unnamed[0])
    assert unnamed[1] == "boris · Admin"
    assert re.search(r">V</span>\s*<span class=\"who\">Vera Novak<small>Admin", named[0])
    assert named[1] == "Vera Novak · Admin"


def test_shown_name_is_full_name_else_username(db: None) -> None:
    named = Member(username="jo", first_name="Jo", last_name="Smith")
    bare = Member(username="jo2")
    assert named.shown_name == "Jo Smith"
    assert bare.shown_name == "jo2"
