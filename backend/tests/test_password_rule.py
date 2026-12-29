"""The rule shown on the password forms says what validate_password checks."""
from __future__ import annotations

from pathlib import Path

import pytest

from utils.password import _MIN_LENGTH, PASSWORD_RULE, validate_password


def test_rule_names_every_check():
    assert f"At least {_MIN_LENGTH} characters" in PASSWORD_RULE
    for part in ("uppercase letter", "lowercase letter", "digit"):
        assert part in PASSWORD_RULE


@pytest.mark.parametrize("password", ["Abcdefg1", "correct-Horse-9", "ÄÖÜxyzA1"])
def test_a_password_that_follows_the_rule_is_accepted(password):
    assert validate_password(password) is None


@pytest.mark.parametrize("password, missing", [
    ("Abcdef1", "at least 8"),
    ("correct-horse-9", "uppercase"),
    ("CORRECT-HORSE-9", "lowercase"),
    ("Correct-Horse", "digit"),
])
def test_each_part_of_the_rule_is_enforced(password, missing):
    assert missing in (validate_password(password) or "")


def test_password_rule_matches_the_frontend():
    ts = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "password.ts"
    if not ts.exists():  # backend copied on its own (image build)
        pytest.skip("frontend sources not present")
    assert f"'{PASSWORD_RULE}'" in ts.read_text(encoding="utf-8")
