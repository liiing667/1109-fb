module BusinessTime
  module Pause
    # Replays the notification stream against the immutable SLA ledger.
    # Notifications are never used to recompute a deadline: the case report is
    # the source of truth, and each dispatched notice is checked against it.
    class NotificationReplayer
      DEFAULT_DUE_SOON_LEAD_SECONDS = 30 * 60

      def initialize(due_soon_lead_seconds = DEFAULT_DUE_SOON_LEAD_SECONDS)
        @due_soon_lead_seconds = due_soon_lead_seconds
      end

      def reconcile(report, events)
        deadline_epoch = TimeConversion.epoch(report['effective_deadline_at'])
        seen_keys = {}

        Array(events).sort_by(&:sent_epoch).map do |event|
          duplicate_delivery = seen_keys.key?(event.idempotency_key)
          seen_keys[event.idempotency_key] = true
          audit_event(event, deadline_epoch, duplicate_delivery)
        end
      end

      def expected_policy(report, now, lead_seconds = @due_soon_lead_seconds)
        deadline_epoch = TimeConversion.epoch(report['effective_deadline_at'])
        now_epoch = TimeConversion.epoch(now)
        expected = []

        if now_epoch >= deadline_epoch - lead_seconds
          expected << {
            'kind' => 'due_soon',
            'scheduled_at' => TimeConversion.iso(deadline_epoch - lead_seconds)
          }
        end
        if now_epoch >= deadline_epoch
          expected << {
            'kind' => 'overdue',
            'scheduled_at' => TimeConversion.iso(deadline_epoch)
          }
        end
        expected
      end

      def replay(report, events, now)
        audited = reconcile(report, events)
        accepted_overdue = audited.select do |event|
          event['kind'] == 'overdue' && event['reconciliation_status'] == 'accepted' && !event['duplicate_delivery']
        end
        final = accepted_overdue.max_by { |event| event['sent_epoch'] }

        {
          'case_id' => report['case_id'],
          'now_at' => TimeConversion.iso(TimeConversion.epoch(now)),
          'effective_deadline_at' => report['effective_deadline_at'],
          'events' => audited,
          'expected_policy' => expected_policy(report, now),
          'duplicate_delivery_count' => audited.count { |event| event['duplicate_delivery'] },
          'rejected_early_count' => audited.count { |event| event['reconciliation_status'] == 'rejected_early' },
          'accepted_overdue_count' => accepted_overdue.size,
          'final_notification' => final
        }
      end

      private

      def audit_event(event, deadline_epoch, duplicate_delivery)
        status =
          if event.kind == 'overdue'
            event.sent_epoch >= deadline_epoch ? 'accepted' : 'rejected_early'
          elsif event.kind == 'due_soon'
            event.sent_epoch <= deadline_epoch ? 'accepted' : 'misclassified_after_deadline'
          else
            'accepted'
          end

        {
          'id' => event.id,
          'case_id' => event.case_id,
          'kind' => event.kind,
          'scheduled_at' => TimeConversion.iso(event.scheduled_epoch),
          'sent_at' => TimeConversion.iso(event.sent_epoch),
          'sent_epoch' => event.sent_epoch,
          'idempotency_key' => event.idempotency_key,
          'calendar_version_id' => event.calendar_version_id,
          'calculated_deadline_at' => event.calculated_deadline_at,
          'duplicate_delivery' => duplicate_delivery,
          'reconciliation_status' => status,
          'reason' => reason_for(event, status, deadline_epoch)
        }
      end

      def reason_for(event, status, deadline_epoch)
        case status
        when 'rejected_early'
          "overdue notice sent #{deadline_epoch - event.sent_epoch} seconds before the frozen effective deadline"
        when 'misclassified_after_deadline'
          'due-soon notice was delivered after the effective deadline'
        when 'accepted'
          if event.kind == 'overdue'
            'overdue notice is at or after the reconciled deadline'
          else
            'notification matches the replay ledger'
          end
        else
          status
        end
      end
    end
  end
end
