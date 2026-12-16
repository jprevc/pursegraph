"""The recover_admin command: regains access for a locked-out admin."""

from ._admin_command import AdminCommand, CommandError


class Command(AdminCommand):
    """Resets a locked-out admin's password and access."""

    help = (
        "Regain access as a locked-out admin: set a new password, reactivate the Member, "
        "make them an admin and clear their failed-login lockout."
    )

    def get_member(self, Member, username):
        """Returns the existing Member with the username, locked for update, or stops when there is none."""
        try:
            return Member.objects.select_for_update().get(username=username)
        except Member.DoesNotExist:
            raise CommandError(
                f"No Member named {username!r}. Use create_admin to make one."
            ) from None

    def success_message(self, username):
        """Returns the message printed once the admin is recovered."""
        return f"Recovered admin {username!r}."
