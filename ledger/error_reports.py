"""What an error report may say about a parse failure: the parser and the kind of failure, never
the Statement. Grouped by both, so one broken parser is one issue however many Statements trip it."""

import logging

import sentry_sdk

from .parsers import ParseError

logger = logging.getLogger(__name__)


def report_parse_error(error: ParseError) -> None:
    """Log one ERROR for `error`. It carries no traceback or exception: their messages can quote rows."""
    parser = error.parser or "unknown"
    with sentry_sdk.new_scope() as scope:
        scope.fingerprint = ["parse-error", parser, error.kind]
        scope.set_tag("parser", parser)
        logger.error("Statement parse failed in %s: %s", parser, error.kind)
