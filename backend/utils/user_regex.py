"""Regular expressions written by users: alert rules, the predictor blacklist.

They are matched with RE2 (``google-re2``), not with Python's ``re``. ``re``
backtracks, so a pattern with nested repetition can take hours against a short
string, and while it runs it holds the GIL: every request, check and job in
the process stops. RE2 runs in time linear in the input, whatever the pattern.
It is also the engine behind ClickHouse's ``match()``, so syslog rules
(evaluated in ClickHouse) and all other rules accept the same syntax.

RE2 has no backreferences and no lookaround. A pattern that uses them, or is
malformed, is refused when it is saved (:func:`problem`) and never matches.
"""
from __future__ import annotations

import functools

import re2

MAX_PATTERN_LENGTH = 1000


class PatternError(ValueError):
    """The pattern is malformed, too long or uses syntax RE2 does not have."""


def _options(ignore_case: bool) -> re2.Options:
    opts = re2.Options()
    opts.log_errors = False  # the error is returned to the caller instead
    opts.case_sensitive = not ignore_case
    return opts


def _describe(exc: Exception) -> str:
    detail = exc.args[0] if exc.args else ""
    if isinstance(detail, bytes):
        detail = detail.decode("utf-8", errors="replace")
    return str(detail) or "invalid regular expression"


@functools.lru_cache(maxsize=512)
def compile_pattern(pattern: str, ignore_case: bool = False):
    """The compiled pattern. Raises :class:`PatternError`."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise PatternError(f"longer than {MAX_PATTERN_LENGTH} characters")
    try:
        return re2.compile(pattern, _options(ignore_case))
    except re2.error as exc:
        raise PatternError(_describe(exc)) from None


def problem(pattern: str, ignore_case: bool = False) -> str | None:
    """Why the pattern cannot be used, or None if it can."""
    try:
        compile_pattern(pattern, ignore_case)
    except PatternError as exc:
        return str(exc)
    return None


def search(pattern: str, text: str, ignore_case: bool = False) -> bool | None:
    """Whether the pattern occurs in ``text``; None if the pattern is unusable."""
    try:
        compiled = compile_pattern(pattern, ignore_case)
    except PatternError:
        return None
    return compiled.search(text) is not None
