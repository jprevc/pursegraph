"""The create_admin command: makes the first admin Member."""

from ._admin_command import AdminCommand, CommandError


class Command(AdminCommand):
    """Creates an admin Member."""

    help = "Create an admin Member. This is how the first admin is made: there is no first-run web page."

    def get_member(self, Member, username):
        """Returns a new Member for the username, refusing a username already taken."""
        if Member.objects.filter(username=username).exists():
            raise CommandError(
                f"A Member named {username!r} already exists. Use recover_admin to regain access."
            )
        return Member(username=username)

    def success_message(self, username):
        """Returns the message printed once the admin is created."""
        return f"Created admin {username!r}."
