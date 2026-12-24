//! Timestamps the agent sends and receives, in one place.
//!
//! The output formats are exactly those the agent sent before (they are part
//! of the wire format the server parses), so keep them stable.

use jiff::{tz::Offset, Timestamp};

/// The current time in UTC.
pub fn now() -> Timestamp {
    Timestamp::now()
}

/// `2026-12-24T10:00:00Z`: whole seconds, truncated.
pub fn rfc3339_secs(ts: Timestamp) -> String {
    format!("{ts:.0}")
}

/// `2026-12-24T10:00:00.123Z`: always three fractional digits.
pub fn rfc3339_millis(ts: Timestamp) -> String {
    format!("{ts:.3}")
}

/// `2026-12-24T10:00:00.123456+00:00`: as many fractional digits as needed,
/// numeric UTC offset.
pub fn rfc3339_offset(ts: Timestamp) -> String {
    ts.display_with_offset(Offset::UTC).to_string()
}

/// A Unix timestamp in microseconds, as journald reports it.
pub fn from_micros(us: i64) -> Option<Timestamp> {
    Timestamp::from_microsecond(us).ok()
}

/// Parse a strict RFC 3339 timestamp with seconds and an offset (`Z` or
/// `+HH:MM`). Anything else, including the looser ISO 8601 forms and bracketed
/// annotations jiff would accept, is rejected.
pub fn parse_rfc3339(s: &str) -> Option<Timestamp> {
    if !is_rfc3339_shape(s.as_bytes()) {
        return None;
    }
    s.parse().ok()
}

fn is_rfc3339_shape(b: &[u8]) -> bool {
    let digits = |r: std::ops::Range<usize>| b.get(r).is_some_and(|d| d.iter().all(u8::is_ascii_digit));
    if b.len() < 20
        || !digits(0..4)
        || b[4] != b'-'
        || !digits(5..7)
        || b[7] != b'-'
        || !digits(8..10)
        || !matches!(b[10], b'T' | b't' | b' ')
        || !digits(11..13)
        || b[13] != b':'
        || !digits(14..16)
        || b[16] != b':'
        || !digits(17..19)
    {
        return false;
    }
    let mut rest = &b[19..];
    if let Some(frac) = rest.strip_prefix(b".") {
        let n = frac.iter().take_while(|c| c.is_ascii_digit()).count();
        if n == 0 || n > 9 {
            return false;
        }
        rest = &frac[n..];
    }
    match rest {
        [b'Z' | b'z'] => true,
        [b'+' | b'-', h1, h2, b':', m1, m2] => [h1, h2, m1, m2].iter().all(|c| c.is_ascii_digit()),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ts(s: &str) -> Timestamp {
        s.parse().unwrap()
    }

    #[test]
    fn formats_match_the_wire_format() {
        let t = ts("2026-12-24T10:11:12.987654321Z");
        assert_eq!(rfc3339_secs(t), "2026-12-24T10:11:12Z");
        assert_eq!(rfc3339_millis(t), "2026-12-24T10:11:12.987Z");
        assert_eq!(rfc3339_millis(ts("2026-12-24T10:11:12Z")), "2026-12-24T10:11:12.000Z");
        assert_eq!(rfc3339_offset(ts("2026-12-24T10:11:12.5Z")), "2026-12-24T10:11:12.5+00:00");
        assert_eq!(rfc3339_offset(ts("2026-12-24T10:11:12Z")), "2026-12-24T10:11:12+00:00");
    }

    #[test]
    fn journald_micros() {
        let t = from_micros(1_766_571_072_123_456).unwrap();
        assert_eq!(rfc3339_offset(t), "2025-12-24T10:11:12.123456+00:00");
    }

    #[test]
    fn parses_server_and_windows_timestamps() {
        // Python isoformat(), .NET ToString('o'), plain Zulu.
        for s in [
            "2026-12-24T10:11:12+00:00",
            "2026-12-24T10:11:12.123456+00:00",
            "2026-12-24T10:11:12.1234567Z",
            "2026-12-24T12:11:12+02:00",
            "2026-12-24T10:11:12Z",
        ] {
            assert!(parse_rfc3339(s).is_some(), "{s}");
        }
        assert_eq!(parse_rfc3339("2026-12-24T12:11:12+02:00"), Some(ts("2026-12-24T10:11:12Z")));
    }

    #[test]
    fn rejects_anything_else() {
        for s in [
            "",
            "2026-12-24",
            "2026-12-24T10:11Z",
            "2026-12-24T10:11:12",
            "2026-12-24T10:11:12Z[UTC]",
            "2026-12-24T10:11:12+0000",
            "2026-12-24T10:11:12.Z",
            "2026-13-24T10:11:12Z",
            "2026-12-24T10:11:12Z; Remove-Item",
            "2026-12-24T10:11:12.1234567890Z",
        ] {
            assert!(parse_rfc3339(s).is_none(), "{s}");
        }
    }
}
