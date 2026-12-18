"""Forms of the ledger app: uploads, Accounts, pairing, Categories and Rules."""

import base64
import binascii
from decimal import Decimal, InvalidOperation
from typing import cast
from urllib.parse import urlsplit

from django import forms
from django.contrib.auth import get_user_model
from django.db import transaction as db_transaction
from django.db.models import Q
from django.forms.models import model_to_dict
from django.utils.translation import gettext_lazy as _

from .importer import CheckedStatement, NewAccount
from .models import (
    Account,
    AccountIBAN,
    Bank,
    Category,
    Rule,
    Source,
    Subcategory,
    Transaction,
)
from .outcomes import SplitRefused
from .parsers.iban import tidy_iban, valid_iban
from .rules import merchant_words, place_at_top, words_text
from .transfers import pair_by_hand, recognise_transfers_to

NEW = "new"


class MultipleFileInput(forms.FileInput):
    """A file input that accepts several files at once."""

    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """A file field that takes several files and cleans to a list of them."""

    widget = MultipleFileInput

    def clean(self, data, initial=None):
        """Returns the list of cleaned files, empty when none came and none are required."""
        clean_one = super().clean
        if not data:
            return [clean_one(None, initial)] if self.required else []
        return [clean_one(file, initial) for file in data]


class StatementFileForm(forms.Form):
    """The Statement files: uploaded (several at once), or one carried along by the Account step as
    base64 `content`. Cleans to `files`, a list of (filename, content)."""

    file = MultipleFileField(label=_("Statement files"), required=False)
    content = forms.CharField(widget=forms.HiddenInput, required=False)
    filename = forms.CharField(widget=forms.HiddenInput, required=False)

    def clean(self):
        """Returns the cleaned data with `files`, a list of (name, content) pairs, from the upload or the posted content.

        The posted content is a base64 Statement file kept from an earlier step.
        """
        super().clean()
        data = self.cleaned_data
        if uploads := data.get("file"):
            data["files"] = [(upload.name, upload.read()) for upload in uploads]
        elif data.get("content") and data.get("filename"):
            try:
                data["files"] = [
                    (data["filename"], base64.b64decode(data["content"], validate=True))
                ]
            except binascii.Error as err:
                raise forms.ValidationError(_("Upload the Statement file again.")) from err
        else:
            self.add_error("file", _("Choose a Statement file."))
        return data


class AccountForm(forms.Form):
    """Which Account a Statement goes into, when its IBAN didn't tell: one of the Statement's bank,
    or a new one."""

    account = forms.ChoiceField(
        label=_("Account"),
        widget=forms.RadioSelect,
        error_messages={"required": _("Choose an Account.")},
    )
    new_account_name = forms.CharField(label=_("Name"), max_length=100, required=False)
    owners = forms.ModelMultipleChoiceField(
        label=_("Owners"),
        queryset=get_user_model().objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        help_text=_("Several owners make it a joint Account."),
    )

    def __init__(self, *args, statement: CheckedStatement, **kwargs):
        """Offers the Accounts of the Statement's bank and a new one, and preselects the likeliest Account."""
        super().__init__(*args, **kwargs)
        bank = Bank(statement.parsed.bank)
        # Offered with their owners.
        self.accounts = accounts = list(
            Account.objects.filter(bank=bank).prefetch_related("owners")
        )
        cast(forms.ChoiceField, self.fields["account"]).choices = [
            *((str(account.pk), account.name) for account in accounts),
            (NEW, _("A new %(bank)s Account") % {"bank": bank.label}),
        ]
        cast(forms.ModelMultipleChoiceField, self.fields["owners"]).queryset = (
            get_user_model().objects.filter(is_active=True).order_by("username")
        )
        if not accounts:
            self.initial.update(account=NEW, new_account_name=bank.label)
        elif len(accounts) == 1 and not statement.parsed.iban:
            # A Statement with no IBAN (a Revolut CSV) most likely goes into the bank's only Account.
            self.initial["account"] = str(accounts[0].pk)

    def clean(self):
        """Refuses a new Account that has no name."""
        super().clean()
        data = self.cleaned_data
        if data.get("account") == NEW and not data.get("new_account_name", "").strip():
            self.add_error("new_account_name", _("Name the new Account."))
        return data

    def chosen_account(self) -> Account | NewAccount:
        """Returns the existing Account chosen, or a NewAccount from the name and owners given."""
        if self.cleaned_data["account"] == NEW:
            return NewAccount(
                self.cleaned_data["new_account_name"].strip(), tuple(self.cleaned_data["owners"])
            )
        return Account.objects.get(pk=self.cleaned_data["account"])


class AccountAdminForm(forms.ModelForm):
    """An Account as admins edit it: its name, bank, owners and IBANs, one per line.

    An Account keeps its bank while it has Statements, and one with no Statements needs an IBAN, since only
    an IBAN makes money moved to it a Transfer."""

    ibans = forms.CharField(
        label=_("IBANs"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=_("One per line; several when the bank re-issued the Account."),
    )

    class Meta:
        model = Account
        fields = ["name", "bank", "owners"]
        widgets = {"owners": forms.CheckboxSelectMultiple}
        help_texts = {
            "bank": _(
                "“Other” is for an Account whose Statements aren't imported, such as savings at another bank. "
                "Money moved to its IBANs counts as a Transfer."
            ),
            "owners": _("Several owners make it a joint Account, shown in the Joint bucket."),
        }
        error_messages = {"owners": {"required": _("Choose at least one Member.")}}

    def __init__(self, *args, **kwargs):
        """Offers active Members as owners, plus the Account's current owners, and fills in the Account's IBANs."""
        super().__init__(*args, **kwargs)
        # A deactivated Member stays on offer only for the Accounts they already own.
        owners = (
            Q(is_active=True) | Q(pk__in=self.instance.owners.all())
            if self.instance.pk
            else Q(is_active=True)
        )
        cast(forms.ModelChoiceField, self.fields["owners"]).queryset = (
            get_user_model().objects.filter(owners).order_by("username")
        )
        if self.instance.pk:
            self.initial["ibans"] = "\n".join(self.instance.ibans.values_list("iban", flat=True))

    def clean_name(self):
        """Returns the name without surrounding whitespace."""
        return self.cleaned_data["name"].strip()

    def clean_bank(self):
        """Returns the bank, refusing a change when the Account already has Statements."""
        bank = self.cleaned_data["bank"]
        if self.instance.pk and bank != self.instance.bank and self.instance.statements.exists():
            raise forms.ValidationError(_("An Account with Statements keeps its bank."))
        return bank

    def clean_ibans(self) -> list[str]:
        """Returns the IBANs entered, one per line, tidied and without repeats.

        :raises forms.ValidationError: for an invalid IBAN or one already on another Account.
        """
        lines = map(tidy_iban, self.cleaned_data["ibans"].splitlines())
        ibans = list(dict.fromkeys(iban for iban in lines if iban))
        errors = [
            _("%(iban)s is not a valid IBAN.") % {"iban": iban}
            for iban in ibans
            if not valid_iban(iban)
        ]
        taken = AccountIBAN.objects.filter(iban__in=ibans).select_related("account")
        if self.instance.pk:
            taken = taken.exclude(account=self.instance)
        errors += [
            _("%(iban)s is already an IBAN of %(account)s.")
            % {"iban": taken_iban.iban, "account": taken_iban.account}
            for taken_iban in taken
        ]
        if errors:
            raise forms.ValidationError(errors)
        return ibans

    def clean(self):
        """Returns the cleaned data, refusing an Account with bank Other that has no IBAN."""
        super().clean()
        data = self.cleaned_data
        if data.get("bank") == Bank.OTHER and not data.get("ibans", True):
            self.add_error(
                "ibans",
                _("An Account with no Statements needs an IBAN to recognise Transfers to it."),
            )
        return data

    def save(self, commit=True) -> Account:
        """Saves the Account and its IBANs; the Transactions already imported that pay to or from an IBAN it
        adds become Transfers. Always commits."""
        with db_transaction.atomic():
            account = super().save()
            ibans = self.cleaned_data["ibans"]
            account.ibans.exclude(iban__in=ibans).delete()
            kept = set(account.ibans.values_list("iban", flat=True))
            added = [iban for iban in ibans if iban not in kept]
            AccountIBAN.objects.bulk_create(
                AccountIBAN(account=account, iban=iban) for iban in added
            )
            recognise_transfers_to(added)
        return account


TRANSFER = "transfer"


PAIR_WITH = "pair-"


class OutcomeForm(forms.Form):
    """A manual outcome for `transaction`: a Subcategory's id or TRANSFER; for an ambiguous pairing, also
    PAIR_WITH and the id of one of its candidates."""

    outcome = forms.ChoiceField(label=_("Outcome"))

    def __init__(self, *args, transaction: Transaction, **kwargs):
        """Offers the Subcategories, Transfer and the Transaction's pairing candidates as outcomes."""
        super().__init__(*args, **kwargs)
        self.transaction = transaction
        self.candidates = {
            f"{PAIR_WITH}{candidate.pk}": candidate
            for candidate in transaction.pairing_candidates()
        }
        cast(forms.ChoiceField, self.fields["outcome"]).choices = [
            *((str(subcategory.pk), subcategory.name) for subcategory in Subcategory.objects.all()),
            (TRANSFER, _("Transfer")),
            *((value, str(candidate)) for value, candidate in self.candidates.items()),
        ]

    def save(self) -> None:
        """Saves the chosen outcome: pairs the Transaction by hand with the candidate, or applies the other choice."""
        value = self.cleaned_data["outcome"]
        if value in self.candidates:
            pair_by_hand(self.transaction, self.candidates[value])
        else:
            subcategory = None if value == TRANSFER else Subcategory.objects.get(pk=value)
            self.transaction.set_outcome(subcategory, source=Source.MANUAL)


def split_parts(data, transaction: Transaction) -> list[tuple[Subcategory, Decimal]]:
    """The Parts the Split editor posted for `transaction`: `subcategory`, one Subcategory id per Part, and
    `amount-<pk>`, the Transaction's amount of each Part in the same order, unsigned and typed either way ("61,20" or
    "61.20"), signed here as the Transaction is. `ledger.outcomes.split` judges them; this refuses only what it can't
    read."""
    ids = data.getlist("subcategory")
    amounts = data.getlist(f"amount-{transaction.pk}")
    if len(amounts) != len(ids) or not all(pk.isdigit() for pk in ids):
        raise SplitRefused(_("The Parts weren't sent whole. Try again."))
    subcategories = Subcategory.objects.select_related("category").in_bulk(map(int, ids))
    if len(subcategories) != len(set(ids)):
        raise SplitRefused(_("A Subcategory was deleted meanwhile."))
    sign = -1 if transaction.amount < 0 else 1
    parts = []
    for number, (pk, typed) in enumerate(zip(ids, amounts, strict=True), start=1):
        amount = _typed_amount(typed)
        if amount is None:
            raise SplitRefused(_("Part %(number)d needs an amount.") % {"number": number})
        parts.append((subcategories[int(pk)], sign * amount))
    return parts


def _typed_amount(typed: str) -> Decimal | None:
    """An amount as a Member types it, "1.234,56", "61,20" or "61.20", with or without "€", as a size; None if it
    can't be read."""
    text = "".join(character for character in typed if character.isdigit() or character in ",.")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


class CategoryForm(forms.Form):
    """The form to add or edit a Category: its name and kind."""

    name = forms.CharField(
        label=_("Name"), max_length=100, error_messages={"required": _("Name the Category.")}
    )
    kind = forms.ChoiceField(label=_("Kind"), choices=Category.Kind.choices)


class NameForm(forms.Form):
    """Renames a Category, or names or renames a Subcategory."""

    name = forms.CharField(
        label=_("Name"), max_length=100, error_messages={"required": _("Give it a name.")}
    )


class ThresholdForm(forms.Form):
    """The auto-accept threshold in % sure, the Review queue's unit, in the Suggestions page's steps."""

    threshold = forms.IntegerField(
        label=_("Auto-accept at"), min_value=50, max_value=100, step_size=5
    )


class ApiTokenForm(forms.Form):
    """A new API token: what the API & Webhooks page calls it."""

    name = forms.CharField(label=_("Name"), max_length=100)


class WebhookForm(forms.Form):
    """A new Webhook: what the API & Webhooks page calls it, and the http(s) URL it POSTs to, which may be on a host
    with no domain, such as a Compose service's name."""

    name = forms.CharField(label=_("Name"), max_length=100)
    url = forms.CharField(label=_("URL"), max_length=2000)

    def clean_url(self):
        """Returns the URL without surrounding whitespace.

        :raises forms.ValidationError: unless it is a printable http or https URL with a host.
        """
        url = self.cleaned_data["url"].strip()
        try:
            parts = urlsplit(url)
            parts.port  # noqa: B018 - raises for a port that isn't a number from 0 to 65535
        except ValueError:
            parts = None
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or any(character.isspace() or not character.isprintable() for character in url)
        ):
            raise forms.ValidationError(_("Enter a URL starting with http:// or https://."))
        return url


class RuleForm(forms.ModelForm):
    """A Rule's conditions and outcome: a Subcategory's id, or TRANSFER. A new Rule goes to the top."""

    outcome = forms.ChoiceField(label=_("Outcome"))

    class Meta:
        model = Rule
        fields = ["description_contains", "counterparty_iban", "direction", "account"]
        labels = {"direction": _("Direction")}

    def __init__(self, *args, **kwargs):
        """Offers the direction, Account and outcome choices, and preselects the outcome of an existing Rule."""
        super().__init__(*args, **kwargs)
        cast(forms.ChoiceField, self.fields["direction"]).choices = [
            ("", _("In or out")),
            *Rule.Direction.choices,
        ]
        cast(forms.ModelChoiceField, self.fields["account"]).empty_label = _("Any Account")
        cast(forms.ChoiceField, self.fields["outcome"]).choices = [
            ("", _("Choose an outcome")),
            *(
                (
                    category.name,
                    [
                        (str(subcategory.pk), f"{category.name} › {subcategory.name}")
                        for subcategory in category.subcategories.all()
                    ],
                )
                for category in Category.objects.prefetch_related("subcategories")
            ),
            (_("Transfer"), [(TRANSFER, _("Transfer"))]),
        ]
        if self.instance.pk:
            self.initial.setdefault("outcome", self.instance.subcategory_id or TRANSFER)

    @classmethod
    def from_transaction(cls, transaction: Transaction) -> "RuleForm":
        """A new Rule for Transactions like `transaction`: its counterparty IBAN if it has one, otherwise the
        merchant word from its description, with its outcome."""
        initial: dict = (
            {"counterparty_iban": transaction.counterparty_iban}
            if transaction.counterparty_iban
            else {
                "description_contains": words_text(*merchant_words(transaction.description))[
                    : Rule.DESCRIPTION_LENGTH
                ]
            }
        )
        if transaction.subcategory_id or transaction.is_transfer:
            initial["outcome"] = transaction.subcategory_id or TRANSFER
        return cls(initial=initial)

    def draft(self) -> tuple[Rule, bool]:
        """The Rule this form describes so far, valid or not, unsaved, for the Rule page's preview; and whether
        its outcome is chosen."""
        if self.is_bound:
            self.is_valid()
            data = self.cleaned_data
        else:
            data = {**model_to_dict(self.instance), **self.initial}
        account = data.get("account")
        if isinstance(account, int):
            account = Account.objects.filter(pk=account).first()
        outcome = str(data.get("outcome") or "")
        subcategory = (
            Subcategory.objects.select_related("category").filter(pk=outcome).first()
            if outcome.isdigit()
            else None
        )
        draft = Rule(
            pk=self.instance.pk,
            position=self.instance.position,
            description_contains=(data.get("description_contains") or "").strip(),
            counterparty_iban=tidy_iban(data.get("counterparty_iban") or ""),
            direction=data.get("direction") or "",
            account=account,
            subcategory=subcategory,
        )
        return draft, bool(subcategory) or outcome == TRANSFER

    def clean_description_contains(self):
        """Returns the text to match in the description without surrounding whitespace."""
        return self.cleaned_data["description_contains"].strip()

    def clean_counterparty_iban(self):
        """Returns the counterparty IBAN tidied to its standard form."""
        return tidy_iban(self.cleaned_data["counterparty_iban"])

    def clean(self):
        """Returns the cleaned data, refusing a Rule with no condition."""
        super().clean()
        data = self.cleaned_data
        if not any(
            data.get(field)
            for field in ("description_contains", "counterparty_iban", "direction", "account")
        ):
            raise forms.ValidationError(_("Give the Rule at least one condition."))
        return data

    def save(self, commit=True) -> Rule:
        """Returns the Rule with its Subcategory set from the outcome (None for a Transfer), new Rules going to the top."""
        rule = super().save(commit=False)
        value = self.cleaned_data["outcome"]
        rule.subcategory = None if value == TRANSFER else Subcategory.objects.get(pk=value)
        if rule.pk:
            rule.save()
        else:
            place_at_top(rule)
        return rule
