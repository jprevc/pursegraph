"""The parser module: turns a Statement file's content into a ParsedStatement.

`parse()` is the only entry point. It either returns the whole parsed Statement or raises
ParseError; it never returns a partial result, and anything it doesn't recognise is an error.
"""

from django.utils.translation import gettext as _

from .types import ParsedRow, ParsedStatement, ParseError, Totals

__all__ = ["parse", "parse_pdf_text", "ParsedRow", "ParsedStatement", "ParseError", "Totals"]


def parse(content: bytes, format: str) -> ParsedStatement:
    """Parse a Statement file. `format` is "csv" or "pdf"."""
    if format == "csv":
        from . import revolut_csv

        return _named("revolut_csv", revolut_csv.parse, content)
    from . import otp_pdf, pdf_text

    text = _named("pdf", pdf_text.extract_text, content)
    if otp_pdf.is_statement(text):
        # Only the layout text keeps OTP's payee and description columns apart.
        text = _named("pdf", pdf_text.extract_text, content, layout=True)
    return parse_pdf_text(text)


def _named(parser: str, function, *args, **kwargs):
    """Call `function`; a ParseError it raises says which parser it came from."""
    try:
        return function(*args, **kwargs)
    except ParseError as error:
        error.parser = error.parser or parser
        raise


def parse_pdf_text(text: str) -> ParsedStatement:
    """Parse a PDF Statement's extracted text, detecting the bank from it."""
    if "BANKA SPARKASSE" in text and "IZPISEK TRANSAKCIJSKEGA RAČUNA" in text:
        from . import sparkasse_pdf

        return _named("sparkasse_pdf", sparkasse_pdf.parse, text)
    from . import otp_pdf

    if otp_pdf.is_statement(text):
        return _named("otp_pdf", otp_pdf.parse, text)
    if "Bank Statement Nr." in text and "• BIC: NTSBDEB1" in text:
        from . import n26_pdf

        return _named("n26_pdf", n26_pdf.parse, text)
    # After N26, whose rows may name Revolut as a counterparty's bank.
    if "Revolut Bank UAB" in text:
        from . import revolut_pdf

        return _named("revolut_pdf", revolut_pdf.parse, text)
    error = ParseError(_("This PDF is not a Statement of a supported bank."))
    error.parser = "unknown_pdf"
    raise error
