require 'json'

module BusinessTime
  module Pause
    # A deterministic real-case replay spanning:
    #   * one case with two logical pauses (the second has an overlapping
    #     repeated delivery), crossing a week and the 2025 North American
    #     spring-forward transition;
    #   * an unpaused control case;
    #   * another normal user's pause on a different case;
    #   * a calendar v1 -> v2 change that affects only a later accepted case;
    #   * an early stale-calendar overdue notice, a reminder and the final
    #     idempotent overdue notice;
    #   * JSON/database restart recomputation.
    module CanonicalReplay
      TARGET_CASE_ID = 'CASE-PAUSE-001'
      CONTROL_CASE_ID = 'CASE-NO-PAUSE-002'
      OTHER_CASE_ID = 'CASE-OTHER-003'
      NEW_CASE_ID = 'CASE-CALENDAR-V2-004'
      REPLAY_NOW = '2025-03-11T10:00:05-04:00'

      module_function

      def registry
        v1 = CalendarVersion.new(
          id: 'duty-us-eastern-v1',
          time_zone_name: 'America/New_York',
          valid_from: '2024-01-01T00:00:00-05:00',
          valid_to: '2025-03-10T00:00:00-04:00',
          weekly_windows: weekday_windows(9, 17),
          closed_dates: %w[2025-01-20 2025-02-17 2025-05-26],
          note: 'Acceptance-time duty calendar: weekdays 09:00-17:00 local.'
        )
        v2 = CalendarVersion.new(
          id: 'duty-us-eastern-v2',
          time_zone_name: 'America/New_York',
          valid_from: '2025-03-10T00:00:00-04:00',
          valid_to: nil,
          weekly_windows: weekday_windows(8, 16),
          closed_dates: %w[2025-05-26],
          note: 'Revised segment: weekdays 08:00-16:00 local for new acceptances.'
        )
        CalendarRegistry.new([v1, v2])
      end

      def database
        db = Database.new

        db.add_case(CaseRecord.new(
          id: TARGET_CASE_ID, user_id: 'u-1001',
          accepted_at: '2025-03-07T15:00:00-05:00',
          calendar_version_id: 'duty-us-eastern-v1',
          required_seconds: 2 * 60 * 60, status: 'in_progress'
        ))
        db.add_case(CaseRecord.new(
          id: CONTROL_CASE_ID, user_id: 'u-1001',
          accepted_at: '2025-03-07T15:00:00-05:00',
          calendar_version_id: 'duty-us-eastern-v1',
          required_seconds: 2 * 60 * 60, status: 'completed'
        ))
        db.add_case(CaseRecord.new(
          id: OTHER_CASE_ID, user_id: 'u-2002',
          accepted_at: '2025-03-10T09:00:00-04:00',
          calendar_version_id: 'duty-us-eastern-v1',
          required_seconds: 8 * 60 * 60, status: 'paused'
        ))
        db.add_case(CaseRecord.new(
          id: NEW_CASE_ID, user_id: 'u-3003',
          accepted_at: '2025-03-10T08:30:00-04:00',
          calendar_version_id: 'duty-us-eastern-v2',
          required_seconds: 30 * 60, status: 'open'
        ))

        db.add_work_segment(WorkSegment.new(
          id: 'WORK-TARGET-01', case_id: TARGET_CASE_ID, user_id: 'u-1001',
          started_at: '2025-03-07T15:00:00-05:00',
          ended_at: '2025-03-07T16:00:00-05:00'
        ))

        db.add_pause(PauseRecord.new(
          id: 'PAUSE-TARGET-ROUND-1', case_id: TARGET_CASE_ID, user_id: 'u-1001', round: 1,
          started_at: '2025-03-07T16:00:00-05:00',
          ended_at: '2025-03-10T09:00:00-04:00',
          idempotency_key: 'pause:CASE-PAUSE-001:round-1'
        ))
        db.add_pause(PauseRecord.new(
          id: 'PAUSE-TARGET-ROUND-2', case_id: TARGET_CASE_ID, user_id: 'u-1001', round: 2,
          started_at: '2025-03-10T09:00:00-04:00',
          ended_at: '2025-03-11T09:00:00-04:00',
          idempotency_key: 'pause:CASE-PAUSE-001:round-2'
        ))
        # Repeated/overlapping delivery of the second pause segment.
        db.add_pause(PauseRecord.new(
          id: 'PAUSE-TARGET-ROUND-2-REPEAT', case_id: TARGET_CASE_ID, user_id: 'u-1001', round: 2,
          started_at: '2025-03-10T11:00:00-04:00',
          ended_at: '2025-03-10T13:00:00-04:00',
          idempotency_key: 'pause:CASE-PAUSE-001:round-2:repeat-1',
          duplicate_of: 'PAUSE-TARGET-ROUND-2'
        ))
        # A different normal user's pause must never enter CASE-PAUSE-001.
        db.add_pause(PauseRecord.new(
          id: 'PAUSE-OTHER-USER-01', case_id: OTHER_CASE_ID, user_id: 'u-2002', round: 1,
          started_at: '2025-03-11T09:00:00-04:00',
          ended_at: '2025-03-11T10:00:00-04:00',
          idempotency_key: 'pause:CASE-OTHER-003:round-1'
        ))

        db.add_notification(NotificationEvent.new(
          id: 'NOTIFY-EARLY-OVERDUE-001', case_id: TARGET_CASE_ID, kind: 'overdue',
          scheduled_at: '2025-03-11T09:05:00-04:00', sent_at: '2025-03-11T09:05:00-04:00',
          idempotency_key: 'notify:CASE-PAUSE-001:overdue:stale-v2-0900',
          calendar_version_id: 'duty-us-eastern-v2',
          calculated_deadline_at: '2025-03-11T09:00:00-04:00',
          note: 'Early notice produced by recomputing an old case with the new calendar.'
        ))
        db.add_notification(NotificationEvent.new(
          id: 'NOTIFY-DUE-SOON-001', case_id: TARGET_CASE_ID, kind: 'due_soon',
          scheduled_at: '2025-03-11T09:30:00-04:00', sent_at: '2025-03-11T09:30:00-04:00',
          idempotency_key: 'notify:CASE-PAUSE-001:due-soon:2025-03-11T0930',
          calendar_version_id: 'duty-us-eastern-v1'
        ))
        db.add_notification(NotificationEvent.new(
          id: 'NOTIFY-FINAL-OVERDUE-001', case_id: TARGET_CASE_ID, kind: 'overdue',
          scheduled_at: '2025-03-11T10:00:00-04:00', sent_at: '2025-03-11T10:00:05-04:00',
          idempotency_key: 'notify:CASE-PAUSE-001:overdue:2025-03-11T1000',
          calendar_version_id: 'duty-us-eastern-v1'
        ))
        db.add_notification(NotificationEvent.new(
          id: 'NOTIFY-FINAL-OVERDUE-001-DELIVERY-DUP', case_id: TARGET_CASE_ID, kind: 'overdue',
          scheduled_at: '2025-03-11T10:00:00-04:00', sent_at: '2025-03-11T10:00:10-04:00',
          idempotency_key: 'notify:CASE-PAUSE-001:overdue:2025-03-11T1000',
          calendar_version_id: 'duty-us-eastern-v1'
        ))

        db
      end

      def build
        cal_registry = registry
        db = database
        calculator = SlaCalculator.new(cal_registry, db)
        reports = db.cases.each_with_object({}) do |(case_id, record), result|
          result[case_id] = calculator.audit_case(record)
        end
        target_report = reports[TARGET_CASE_ID]
        replay = NotificationReplayer.new.replay(
          target_report, db.notifications_for_case(TARGET_CASE_ID), REPLAY_NOW
        )
        {
          registry: cal_registry,
          database: db,
          calculator: calculator,
          reports: reports,
          target_report: target_report,
          notification_replay: replay
        }
      end

      def restarted_build
        first = build
        restored_db = Database.from_json(first[:database].to_json)
        restored_registry = CalendarRegistry.from_h(JSON.parse(JSON.generate(first[:registry].to_h)))
        calculator = SlaCalculator.new(restored_registry, restored_db)
        report = calculator.audit_case(restored_db.find_case(TARGET_CASE_ID))
        replay = NotificationReplayer.new.replay(
          report, restored_db.notifications_for_case(TARGET_CASE_ID), REPLAY_NOW
        )
        { database: restored_db, registry: restored_registry, report: report, replay: replay, first: first }
      end

      def checks(audit = build)
        target = audit[:target_report]
        control = audit[:reports][CONTROL_CASE_ID]
        new_case = audit[:reports][NEW_CASE_ID]
        replay = audit[:notification_replay]
        restart = restarted_build
        restart_report = restart[:report]

        [
          ['acceptance uses frozen v1 rules', target['calendar_version_id'] == 'duty-us-eastern-v1'],
          ['original promised deadline is 2025-03-07 17:00 EST',
            target['original_promised_deadline_epoch'] == TimeConversion.epoch('2025-03-07T17:00:00-05:00')],
          ['two merged pauses restore deadline to 2025-03-11 10:00 EDT',
            target['pause_adjusted_deadline_epoch'] == TimeConversion.epoch('2025-03-11T10:00:00-04:00')],
          ['resume remaining projection matches adjusted deadline', target['ledger_consistent']],
          ['one completed hour leaves one work hour',
            target['completed_work_seconds'] == 3600 && target['remaining_work_seconds'] == 3600],
          ['two logical pause rounds are retained', target['logical_pause_rounds'] == [1, 2]],
          ['repeated interval is unioned and not double counted',
            target['pause_record_duration_seconds'] == 90 * 3600 &&
            target['merged_pause_duration_seconds'] == 88 * 3600 &&
            target['overlapping_repeated_seconds'] == 2 * 3600],
          ['other user pause is scoped out',
            target['other_case_pause_ids_excluded'] == ['PAUSE-OTHER-USER-01'] &&
            target['other_case_pause_duration_seconds_excluded'] == 3600],
          ['unpaused control keeps Friday deadline',
            control['pause_adjusted_deadline_epoch'] == TimeConversion.epoch('2025-03-07T17:00:00-05:00')],
          ['new case uses v2 changed morning segment',
            new_case['calendar_version_id'] == 'duty-us-eastern-v2' &&
            new_case['pause_adjusted_deadline_epoch'] == TimeConversion.epoch('2025-03-10T09:00:00-04:00')],
          ['registry selects v1 at old acceptance and v2 at new acceptance',
            audit[:registry].calendar_for('2025-03-07T15:00:00-05:00').id == 'duty-us-eastern-v1' &&
            audit[:registry].calendar_for('2025-03-10T08:30:00-04:00').id == 'duty-us-eastern-v2'],
          ['early stale-calendar overdue notice is rejected',
            replay['rejected_early_count'] == 1 &&
            replay['events'].first { |event| event['id'] == 'NOTIFY-EARLY-OVERDUE-001' }['reconciliation_status'] == 'rejected_early'],
          ['final overdue notice is unique and accepted',
            replay['accepted_overdue_count'] == 1 &&
            replay['final_notification']['id'] == 'NOTIFY-FINAL-OVERDUE-001' &&
            replay['final_notification']['reconciliation_status'] == 'accepted'],
          ['database restart reproduces the old reconciled date and notification ledger',
            restart_report['pause_adjusted_deadline_epoch'] == target['pause_adjusted_deadline_epoch'] &&
            restart[:replay]['final_notification']['id'] == 'NOTIFY-FINAL-OVERDUE-001']
        ]
      end

      def run
        audit = build
        check_results = checks(audit)
        {
          audit: audit,
          checks: check_results,
          passed: check_results.all? { |_name, ok| ok }
        }
      end

      def weekday_windows(start_hour, end_hour)
        (1..5).each_with_object({}) do |day, windows|
          windows[day] = [[start_hour, 0, end_hour, 0]]
        end
      end
    end
  end
end
