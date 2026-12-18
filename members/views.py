"""Pages for Members: the list, adding, renaming, passwords and invitations."""

from datetime import timedelta

from axes.utils import reset
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import views as auth_views
from django.db import transaction
from django.db.models import Prefetch
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.safestring import SafeString
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST

from ledger.models import Account
from ledger.setup import others_invited
from pursegraph.htmx import announce, wants_the_fragment_alone

from .forms import NewMemberForm, RenameMemberForm
from .links import set_password_link
from .permissions import admin_required


@admin_required
def member_list(request):
    """Shows the list of Members."""
    return _members_page(request)


def _members_page(request, *, confirm=None, dialog=None):
    """The Members page (docs/design/admin.md), or its role cards alone for HTMX: `confirm` is a (kind, Member id)
    confirmed inline under that Member's row, `dialog` the context of the dialog shown open over the page, with its
    `dialog_template` (only without JS: with it, a dialog is swapped in alone)."""
    context = {**_roles(), "confirm": confirm, **(dialog or {})}
    if wants_the_fragment_alone(request):
        response = render(request, "members/_roles.html", {**context, "alone": True})
    else:
        response = render(request, "members/members.html", {**context, "alone": False})
    patch_vary_headers(response, ["HX-Request", "HX-History-Restore-Request"])
    return response


def _roles() -> dict:
    """The Members grouped by role, the section being their state: active admins, active Members, deactivated. Each
    Member with the names of the Accounts they own, and `last_admin` on the only active admin. `only_active_member`
    while the first admin is the only active Member, so the cards end by asking to invite the rest of the Household."""
    members = list(
        get_user_model()
        .objects.prefetch_related(Prefetch("accounts", queryset=Account.objects.order_by("name")))
        .order_by("username")
    )
    admins = [member for member in members if member.is_active and member.is_admin]
    for member in members:
        member.last_admin = len(admins) == 1 and member in admins  # type: ignore[attr-defined]
    return {
        "only_active_member": not others_invited(),
        "groups": [
            {
                "key": "admins",
                "title": _("Admins"),
                "text": _(
                    "Manage Members, Accounts, Categories, API tokens and Webhooks, and do everything a Member does."
                ),
                "members": admins,
            },
            {
                "key": "members",
                "title": _("Members"),
                "text": _("Import their Statements, work the Review queue and read the Dashboard."),
                "members": [
                    member for member in members if member.is_active and not member.is_admin
                ],
            },
            {
                "key": "deactivated",
                "title": _("Deactivated"),
                "text": _("Can't log in. What they imported and decided stays."),
                "members": [member for member in members if not member.is_active],
            },
        ],
        "page_title": _("Members"),
    }


@admin_required
@require_http_methods(["GET", "POST"])
def new_member(request):
    """Invite a Member: a dialog with their name and username, then the dialog with their invite link."""
    form = NewMemberForm(request.POST or None)
    if form.is_valid():
        return _link(request, form.save(), invite=True, new=True)
    return _dialog(request, "members/_invite_dialog.html", {"form": form})


@admin_required
@require_POST
def reset_link(request, pk):
    """A new one-time link for a Member: a password-reset link, or a new invite while they haven't used theirs."""
    member = get_object_or_404(get_user_model(), pk=pk, is_active=True)
    return _link(request, member, invite=not member.has_usable_password())


def _link(request, member, *, invite: bool, new=False):
    """Returns the dialog showing the Member's set-password link and when it expires.

    :param invite: whether the link invites a new Member rather than resets a password.
    """
    return _dialog(
        request,
        "members/_link_dialog.html",
        {
            "member": member,
            "name": member.shown_name,
            "link": set_password_link(request, member),
            "invite": invite,
            "expires": timezone.localtime(
                timezone.now() + timedelta(seconds=settings.PASSWORD_RESET_TIMEOUT)
            ),
        },
        roles=new,
    )


def _dialog(request, template: str, context: dict, *, roles=False):
    """A dialog over the Members page: swapped in alone for HTMX, with the role cards too when they changed (a new
    Member's row); else the page with it open."""
    if not wants_the_fragment_alone(request):
        return _members_page(request, dialog={"dialog_template": template, **context})
    html = render_to_string(template, context, request)
    if roles:
        html += _roles_out_of_band(request)
    return HttpResponse(html)


@admin_required
@require_http_methods(["GET", "POST"])
def set_active(request, pk):
    """Deactivates a Member after an inline confirmation (`active=0`), or reactivates one at once (`active=1`)."""
    if request.method == "GET":
        return _confirm(request, "deactivate", pk)
    with transaction.atomic():
        member = _locked_member(pk)
        active = request.POST.get("active") == "1"
        if not active and _is_last_active_admin(member):
            return _stepped(
                request,
                _("%(name)s is the last active admin and can't be deactivated.")
                % {"name": member.shown_name},
                refused=True,
            )
        # An inactive Member's session stops working: the auth backend no longer returns them.
        member.is_active = active
        member.save(update_fields=["is_active"])
    said = (
        _("%(name)s is active again and can log in.") if active else _("%(name)s is deactivated.")
    ) % {"name": member.shown_name}
    return _stepped(request, said)


@admin_required
@require_http_methods(["GET", "POST"])
def set_admin(request, pk):
    """Makes a Member an admin after an inline confirmation (`admin=1`), or takes the rights away at once
    (`admin=0`)."""
    if request.method == "GET":
        return _confirm(request, "admin", pk)
    with transaction.atomic():
        member = _locked_member(pk)
        admin = request.POST.get("admin") == "1"
        if not admin and _is_last_active_admin(member):
            return _stepped(
                request,
                _("%(name)s is the last active admin and can't lose the admin flag.")
                % {"name": member.shown_name},
                refused=True,
            )
        member.is_admin = admin
        member.save(update_fields=["is_admin"])
    said = (_("%(name)s is now an admin.") if admin else _("%(name)s is no longer an admin.")) % {
        "name": member.shown_name
    }
    return _stepped(request, said)


@admin_required
@require_http_methods(["GET", "POST"])
def rename(request, pk):
    """Renames a Member through a dialog with their name. Only admins rename, any Member, deactivated ones too."""
    member = get_object_or_404(get_user_model(), pk=pk)
    before = member.shown_name
    form = RenameMemberForm(request.POST or None, initial={"name": member.get_full_name()})
    if not form.is_valid():
        return _dialog(
            request, "members/_rename_dialog.html", {"form": form, "m": member, "name": before}
        )
    if form.cleaned_data["name"] == member.get_full_name():
        return _dialog_done(request)
    # The whole name in first_name, also for a Member given a last name outside the app (createsuperuser).
    member.first_name, member.last_name = form.cleaned_data["name"], ""
    member.save(update_fields=["first_name", "last_name"])
    return _dialog_done(
        request,
        said=_("%(before)s is now %(after)s.") % {"before": before, "after": member.shown_name},
    )


def _dialog_done(request, *, said: str | None = None):
    """After a dialog's step on a Member: with HTMX the dialog slot emptied, which closes it, and the role cards
    swapped out of band; else the page by redirect. `said` is announced, or shown on the page."""
    if not wants_the_fragment_alone(request):
        if said:
            messages.success(request, said)
        return redirect("members")
    response = HttpResponse(_roles_out_of_band(request))
    return announce(response, said) if said else response


def _roles_out_of_band(request) -> SafeString:
    return render_to_string("members/_roles.html", {**_roles(), "oob": True}, request)


def _confirm(request, kind: str, pk):
    """The inline confirmation of making a Member an admin (`kind` "admin") or deactivating them: alone for HTMX,
    else the page with it under their row."""
    member = get_object_or_404(get_user_model(), pk=pk)
    if not wants_the_fragment_alone(request):
        return _members_page(request, confirm=(kind, member.pk))
    return render(request, "members/_confirm_member.html", {"m": member, "kind": kind})


def _stepped(request, said: str, *, refused=False):
    """After a step on a Member: with HTMX the role cards again and the step announced, else the page by redirect."""
    if not wants_the_fragment_alone(request):
        (messages.error if refused else messages.success)(request, said)
        return redirect("members")
    return announce(_members_page(request), said)


def _locked_member(pk):
    # Lock every active admin too, so two admins can't demote each other at the same time.
    Member = get_user_model()
    list(Member.objects.select_for_update().filter(is_active=True, is_admin=True).order_by("pk"))
    return get_object_or_404(Member.objects.select_for_update(), pk=pk)


def _is_last_active_admin(member):
    others = get_user_model().objects.filter(is_active=True, is_admin=True).exclude(pk=member.pk)
    return member.is_active and member.is_admin and not others.exists()


class SetPasswordView(auth_views.PasswordResetConfirmView):
    """Where an invite or password-reset link lands: the Member chooses their own password."""

    template_name = "members/set_password.html"
    success_url = reverse_lazy("login")

    def get_user(self, uidb64):
        """Returns the Member for the link, or None when they are deactivated."""
        user = super().get_user(uidb64)
        # A deactivated Member's links stop working.
        return user if user is not None and user.is_active else None

    def form_valid(self, form):
        """Sets the password, clears the Member's failed-login lockout and confirms."""
        response = super().form_valid(form)
        reset(username=form.user.get_username())
        messages.success(self.request, _("Your password is set. Log in with it."))
        return response
