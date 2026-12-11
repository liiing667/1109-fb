require 'helper'

class TestPauseIntervalCalendar < Minitest::Test
  def test_pause_interval_uses_absolute_time_across_spring_forward
    first_pause = BusinessTime::Pause::Interval.new(
      '2025-03-07T16:00:00-05:00',
      '2025-03-10T09:00:00-04:00'
    )

    # The local wall-clock difference is 65 hours, but the March 9 spring
    # forward removes one absolute hour.  Interval math must retain 64 hours.
    assert_equal 64 * 60 * 60, first_pause.duration_seconds
    assert_equal Time.parse('2025-03-10T09:00:00-04:00').to_i, first_pause.end_epoch
  end

  def test_union_merges_touching_and_repeated_pause_segments
    first = BusinessTime::Pause::Interval.new(
      '2025-03-07T16:00:00-05:00',
      '2025-03-10T09:00:00-04:00'
    )
    second = BusinessTime::Pause::Interval.new(
      '2025-03-10T09:00:00-04:00',
      '2025-03-11T09:00:00-04:00'
    )
    repeated = BusinessTime::Pause::Interval.new(
      '2025-03-10T11:00:00-04:00',
      '2025-03-10T13:00:00-04:00'
    )

    merged = BusinessTime::Pause::Interval.union([first, second, repeated])

    assert_equal 1, merged.size
    assert_equal Time.parse('2025-03-07T16:00:00-05:00').to_i, merged.first.start_epoch
    assert_equal Time.parse('2025-03-11T09:00:00-04:00').to_i, merged.first.end_epoch
    assert_equal 88 * 60 * 60, merged.first.duration_seconds
  end

  def test_calendar_expands_only_weekday_windows_in_time_zone
    calendar = BusinessTime::Pause::CalendarVersion.new(
      id: 'test-v1',
      time_zone_name: 'America/New_York',
      weekly_windows: { 1 => [[9, 0, 17, 0]], 2 => [[9, 0, 17, 0]],
                        3 => [[9, 0, 17, 0]], 4 => [[9, 0, 17, 0]],
                        5 => [[9, 0, 17, 0]] }
    )

    result = calendar.query('2025-03-07T00:00:00-05:00', '2025-03-11T23:59:59-04:00')

    assert_equal 3, result.intervals.size
    assert_equal 3, result.stats['window_expansions']
    monday = result.intervals.find { |interval| interval.start_epoch == Time.parse('2025-03-10T09:00:00-04:00').to_i }
    assert_equal Time.parse('2025-03-10T17:00:00-04:00').to_i, monday.end_epoch
  end

  def test_finite_temporary_closure_is_subtracted_from_calendar_interval
    closure = BusinessTime::Pause::Interval.new(
      '2025-03-10T09:00:00-04:00',
      '2025-03-10T12:00:00-04:00'
    )
    calendar = BusinessTime::Pause::CalendarVersion.new(
      id: 'test-closure',
      time_zone_name: 'America/New_York',
      weekly_windows: { 1 => [[9, 0, 17, 0]] },
      closed_intervals: [closure]
    )

    intervals = calendar.working_intervals('2025-03-10T00:00:00-04:00', '2025-03-10T23:59:59-04:00')

    assert_equal 1, intervals.size
    assert_equal Time.parse('2025-03-10T12:00:00-04:00').to_i, intervals.first.start_epoch
    assert_equal Time.parse('2025-03-10T17:00:00-04:00').to_i, intervals.first.end_epoch
    assert_equal 5 * 60 * 60, intervals.first.duration_seconds
  end

  def test_registry_selects_version_by_real_valid_interval
    registry = BusinessTime::Pause::CanonicalReplay.registry

    assert_equal 'duty-us-eastern-v1',
                 registry.calendar_for('2025-03-07T15:00:00-05:00').id
    assert_equal 'duty-us-eastern-v2',
                 registry.calendar_for('2025-03-10T08:30:00-04:00').id
  end

  def test_multi_year_query_grows_with_real_weekday_intervals
    calendar = BusinessTime::Pause::CalendarVersion.new(
      id: 'multi-year',
      time_zone_name: 'America/New_York',
      weekly_windows: { 1 => [[9, 0, 17, 0]], 2 => [[9, 0, 17, 0]],
                        3 => [[9, 0, 17, 0]], 4 => [[9, 0, 17, 0]],
                        5 => [[9, 0, 17, 0]] }
    )

    result = calendar.query('2020-01-01T00:00:00-05:00', '2039-12-31T23:59:59-05:00')

    assert_equal 5218, result.stats['window_expansions']
    assert_equal 5218, result.intervals.size
    assert result.stats['expanded_days'] > 7000
  end
end
