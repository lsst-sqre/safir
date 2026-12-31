### Bug fixes

- Reject empty and whitespace-only durations in `parse_timedelta` and timestamps with a trailing newline in `parse_isodatetime`. An explicit zero duration such as `0s` remains valid.
