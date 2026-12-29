"""API timestamps are UTC with a Z (ratchet).

The schema stores naive UTC. ``dt.isoformat()`` on such a value gives
"2026-10-29T11:14:05", which a browser reads as *local* time. That made every
integration look an hour old and "Stale" (fixed 2026-10-29). Routers format
datetimes with ``services.host_state.iso()``.

The baseline lists the bare ``.isoformat()`` calls that remain on purpose.
A new bare call fails this test.
"""
import re
from pathlib import Path

ROUTERS = Path(__file__).resolve().parent.parent / "routers"
BARE_ISOFORMAT = re.compile(r"\.isoformat\(\)(?!\s*\+\s*[\"']Z[\"'])")

BASELINE = {
    "api_v1.py": 1,             # _audit_value: stored in the audit log's JSON
    "settings/general.py": 1,   # geoip_last_updated: a stored setting value
    "snmp.py": 1,               # _iso_utc appends the Z itself (pattern false positive)
}


def _counts() -> dict[str, int]:
    out = {}
    for path in sorted(ROUTERS.rglob("*.py")):
        n = len(BARE_ISOFORMAT.findall(path.read_text(encoding="utf-8")))
        if n:
            out[path.relative_to(ROUTERS).as_posix()] = n
    return out


def test_no_new_bare_isoformat_in_routers():
    grown = {f: n for f, n in _counts().items() if n > BASELINE.get(f, 0)}
    assert not grown, (
        f"New bare .isoformat() in {grown}: use services.host_state.iso() so the "
        "browser reads the time as UTC, not as local time."
    )


def test_the_baseline_only_goes_down():
    """Lower the baseline when a file is fixed, so it cannot creep back."""
    counts = _counts()
    stale = {f: (n, counts.get(f, 0)) for f, n in BASELINE.items() if counts.get(f, 0) < n}
    assert not stale, f"Lower BASELINE to the current counts (baseline, now): {stale}"


# str() on a naive datetime ("2026-12-28 16:32:29.986949") has the same
# problem: no zone, read as local time (#256). Matched by the column names the
# schema uses for times.
STR_DATETIME = re.compile(r"\bstr\(\s*[\w.]+\.\w*(?:_at|_seen|_time|_since|_until)\s*\)")


def test_no_str_of_a_datetime_column_in_api_code():
    files = sorted(ROUTERS.rglob("*.py")) + [ROUTERS.parent / "main.py"]
    hits = [
        f"{path.relative_to(ROUTERS.parent).as_posix()}: {m.group(0)}"
        for path in files
        for m in STR_DATETIME.finditer(path.read_text(encoding="utf-8"))
    ]
    assert not hits, f"Use services.host_state.iso() instead of str(): {hits}"
