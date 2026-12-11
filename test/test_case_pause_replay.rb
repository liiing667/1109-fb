require 'helper'
require 'json'

class TestCasePauseReplay < Minitest::Test
  EPOCH = ->(value) { BusinessTime::Pause::TimeConversion.epoch(value) }

  def setup
    @audit = BusinessTime::Pause::CanonicalReplay.build
    @target = @audit[:target_report]
    @replay = @audit[:notification_replay]
  end

  def test_canonical_audit_checks_all_pass
    results = BusinessTime::Pause::CanonicalReplay.checks(@audit)
    failures = results.reject { |_name, ok| ok }
    assert_empty failures.map { |name, _| name },
                 failures.map { |name, _| "#{name} failed" }.join('; ')
  end

  def test_acceptance_rule_and_original_committed_deadline_are_frozen
    assert_equal 'duty-us-eastern-v1', @target['calendar_version_id']
    assert_equal EPOCH.call('2025-03-07T15:00:00-05:00'), @target['accepted_epoch']
    assert_equal EPOCH.call('2025-03-07T17:00:00-05:00'),
                 @target['original_promised_deadline_epoch']
  end

  def test_two_pauses_overlap_union_and_resume_remaining_reconcile
    assert_equal [1, 2], @target['logical_pause_rounds']
    assert_equal %w[PAUSE-TARGET-ROUND-1 PAUSE-TARGET-ROUND-2 PAUSE-TARGET-ROUND-2-REPEAT],
                 @target['pause_ids']
    assert_equal 90 * 60 * 60, @target['pause_record_duration_seconds']
    assert_equal 88 * 60 * 60, @target['merged_pause_duration_seconds']
    assert_equal 2 * 60 * 60, @target['overlapping_repeated_seconds']
    assert_equal 1, @target['merged_pause_intervals'].size
    assert_equal EPOCH.call('2025-03-07T16:00:00-05:00'),
                 @target['merged_pause_intervals'].first['start_epoch']
    assert_equal EPOCH.call('2025-03-11T09:00:00-04:00'),
                 @target['merged_pause_intervals'].first['end_epoch']

    assert_equal 3600, @target['completed_work_seconds']
    assert_equal 3600, @target['remaining_work_seconds']
    assert_equal EPOCH.call('2025-03-11T09:00:00-04:00'), @target['resumed_epoch']
    assert_equal EPOCH.call('2025-03-11T10:00:00-04:00'),
                 @target['pause_adjusted_deadline_epoch']
    assert_equal EPOCH.call('2025-03-11T10:00:00-04:00'),
                 @target['resume_projected_deadline_epoch']
    assert @target['ledger_consistent']
    assert_equal 88 * 60 * 60, @target['deadline_extension_seconds']
  end

  def test_unpaused_control_keeps_original_friday_deadline
    control = @audit[:reports][BusinessTime::Pause::CanonicalReplay::CONTROL_CASE_ID]
    assert_equal 'duty-us-eastern-v1', control['calendar_version_id']
    assert_equal EPOCH.call('2025-03-07T17:00:00-05:00'),
                 control['pause_adjusted_deadline_epoch']
    assert_equal 0, control['merged_pause_duration_seconds']
  end

  def test_new_calendar_version_only_affects_new_case
    new_case = @audit[:reports][BusinessTime::Pause::CanonicalReplay::NEW_CASE_ID]
    assert_equal 'duty-us-eastern-v2', new_case['calendar_version_id']
    assert_equal EPOCH.call('2025-03-10T09:00:00-04:00'),
                 new_case['pause_adjusted_deadline_epoch']

    old_case = @audit[:reports][BusinessTime::Pause::CanonicalReplay::TARGET_CASE_ID]
    assert_equal 'duty-us-eastern-v1', old_case['calendar_version_id']
    assert_not_equal new_case['calendar_version_id'], old_case['calendar_version_id']
  end

  def test_other_users_pause_is_not_scoped_into_target_round
    assert_equal ['PAUSE-OTHER-USER-01'], @target['other_case_pause_ids_excluded']
    assert_equal 3600, @target['other_case_pause_duration_seconds_excluded']
    assert_includes @audit[:database].pauses_for_case('CASE-OTHER-003').map(&:id),
                    'PAUSE-OTHER-USER-01'
    refute_includes @audit[:database].pauses_for_case('CASE-PAUSE-001').map(&:id),
                    'PAUSE-OTHER-USER-01'
  end

  def test_naive_cross_case_aggregation_would_extend_deadline_one_hour_too_far
    v1 = @audit[:registry].fetch('duty-us-eastern-v1')
    work_intervals = v1.query(
      '2025-03-07T15:00:00-05:00',
      '2025-03-11T15:00:00-04:00'
    ).intervals
    all_pause_rows = @audit[:database].pauses.map(&:interval)
    contaminated = BusinessTime::Pause::Interval.subtract(work_intervals, all_pause_rows)

    result = BusinessTime::Pause::WorkScheduler.schedule(
      '2025-03-07T15:00:00-05:00', 2 * 60 * 60, contaminated
    )

    assert_equal EPOCH.call('2025-03-11T11:00:00-04:00'), result.deadline_epoch
  end

  def test_notification_replay_flags_early_notice_and_keeps_final_once
    statuses = @replay['events'].each_with_object({}) do |event, hash|
      hash[event['id']] = event['reconciliation_status']
    end

    assert_equal 'rejected_early', statuses['NOTIFY-EARLY-OVERDUE-001']
    assert_equal 'accepted', statuses['NOTIFY-DUE-SOON-001']
    assert_equal 'accepted', statuses['NOTIFY-FINAL-OVERDUE-001']
    assert_equal true, @replay['events']
      .find { |event| event['id'] == 'NOTIFY-FINAL-OVERDUE-001-DELIVERY-DUP' }['duplicate_delivery']
    assert_equal 1, @replay['rejected_early_count']
    assert_equal 1, @replay['accepted_overdue_count']
    assert_equal 'NOTIFY-FINAL-OVERDUE-001', @replay['final_notification']['id']
    assert_equal EPOCH.call('2025-03-11T10:00:05-04:00'),
                 @replay['final_notification']['sent_epoch']
    assert_equal ['due_soon', 'overdue'], @replay['expected_policy'].map { |item| item['kind'] }
  end

  def test_database_json_restart_recomputes_same_old_date_and_notifications
    restart = BusinessTime::Pause::CanonicalReplay.restarted_build

    assert_equal @target['pause_adjusted_deadline_epoch'],
                 restart[:report]['pause_adjusted_deadline_epoch']
    assert_equal @target['original_promised_deadline_epoch'],
                 restart[:report]['original_promised_deadline_epoch']
    assert_equal @target['merged_pause_duration_seconds'],
                 restart[:report]['merged_pause_duration_seconds']
    assert_equal 'NOTIFY-FINAL-OVERDUE-001',
                 restart[:replay]['final_notification']['id']
    assert_equal 1, restart[:replay]['accepted_overdue_count']

    # The serialized database is ordinary JSON and can be replayed again.
    second_db = BusinessTime::Pause::Database.from_json(restart[:database].to_json)
    assert_equal 4, second_db.pauses.size
    assert_equal 4, second_db.notifications.size
  end

  def test_legacy_business_time_path_remains_available
    start_time = Time.parse('2025-03-07T09:00:00-05:00')
    end_time = Time.parse('2025-03-07T17:00:00-05:00')

    assert_equal 6 * 60 * 60,
                 Time.parse('2025-03-07T10:00:00-05:00')
                   .business_time_until(Time.parse('2025-03-07T16:00:00-05:00'))
    assert_equal end_time, 8.business_hours.after(start_time)
  end
end
