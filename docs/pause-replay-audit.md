# Pause-aware case replay audit

The deterministic fixture in `lib/business_time/pause/canonical_replay.rb`
replays the incident described by the task.  All interval calculations use
absolute Unix epochs; local wall-clock rules are expanded through
`America/New_York`, so the 2025-03-09 spring-forward transition cannot add or
remove a counted work hour.

## Frozen calendar versions

| Version | Local weekday window | Validity | Used by |
|---|---|---|---|
| `duty-us-eastern-v1` | Monday–Friday 09:00–17:00 | through `2025-03-10T00:00:00-04:00` | Old target and control cases |
| `duty-us-eastern-v2` | Monday–Friday 08:00–16:00 | from `2025-03-10T00:00:00-04:00` | Only the later new case |

A case stores its acceptance-time `calendar_version_id`.  Reopening or
recomputing that case after v2 is published still uses v1.

## Target case `CASE-PAUSE-001`

| Reconciliation item | Expected value |
|---|---|
| Accepted at | `2025-03-07T15:00:00-05:00` (`20:00Z`) |
| Required real work | 7,200 seconds |
| Recorded effective work | `15:00–16:00 EST`, 3,600 seconds |
| Original intake promise, no later pauses | `2025-03-07T17:00:00-05:00` (`22:00Z`) |
| First pause | `2025-03-07T16:00:00-05:00` → `2025-03-10T09:00:00-04:00`; 64 absolute hours |
| Second pause | `2025-03-10T09:00:00-04:00` → `2025-03-11T09:00:00-04:00`; 24 hours |
| Repeated overlapping segment | `2025-03-10T11:00–13:00-04:00`; contained in second pause |
| Raw pause-row total | 90 hours |
| Merged pause union | `2025-03-07T16:00-05:00` → `2025-03-11T09:00-04:00`; 88 hours |
| Duplicate overlap removed | 2 hours |
| Work completed before resume | 3,600 seconds |
| Remaining work after resume | 3,600 seconds |
| Resume instant | `2025-03-11T09:00:00-04:00` (`13:00Z`) |
| Reconciled effective deadline | `2025-03-11T10:00:00-04:00` (`14:00Z`) |
| Deadline extension versus original promise | 88 hours |

The first pause crosses the DST transition.  Its displayed wall-clock span is
65 hours, but the absolute interval is 64 hours; the interval engine uses the
latter.

## Isolation and calendar-version controls

- `CASE-NO-PAUSE-002` has the same acceptance time and work budget but no pause
  rows.  Its deadline remains `2025-03-07T17:00:00-05:00`.
- `CASE-OTHER-003` belongs to another user and has pause
  `PAUSE-OTHER-USER-01` from `2025-03-11T09:00–10:00-04:00`.  The target
  query filters by `case_id` and excludes that hour.  A naive global aggregation
  would move the target deadline to `2025-03-11T11:00:00-04:00`; the
  regression test pins the incorrect result separately from the scoped result.
- `CASE-CALENDAR-V2-004` is accepted at `2025-03-10T08:30:00-04:00` under
  v2 with 1,800 seconds of work.  Its deadline is `2025-03-10T09:00:00-04:00`.
  The same acceptance instant under v1's 09:00 opening would finish at
  `09:30`, proving the changed calendar is not applied retroactively.
- Serializing the database and registry to JSON and rebuilding the calculator
  reproduces the target epochs and final notification.

## Notification replay at `2025-03-11T10:00:05-04:00`

| Notification | Sent at | Reconciliation result |
|---|---|---|
| `NOTIFY-EARLY-OVERDUE-001` | `09:05:00-04:00` | Rejected as 55 minutes early; it used v2 and a computed `09:00` deadline for an old v1 case |
| `NOTIFY-DUE-SOON-001` | `09:30:00-04:00` | Accepted; exactly 30 minutes before the reconciled `10:00` deadline |
| `NOTIFY-FINAL-OVERDUE-001` | `10:00:05-04:00` | Accepted as the final unique overdue notice |
| Final delivery duplicate | `10:00:10-04:00` | Marked duplicate by the same idempotency key |

The replay therefore reports one rejected early overdue notice and one accepted
unique final overdue notice.

## Multi-year query growth

For one weekday window per day from `2020-01-01` through `2039-12-31`, the
calendar expands 7,305 dates and 5,218 real weekday work intervals.  Temporary
closures are finite intervals subtracted from those pieces; the query does not
scan every minute or second in the twenty-year range.

Run the executable replay and regression suite with:

```sh
bundle exec ruby examples/pause_case_replay.rb
bundle exec rake test
```
