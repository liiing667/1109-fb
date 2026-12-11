module BusinessTime
  module Pause
    # Recomputes the immutable acceptance promise and the pause-adjusted SLA
    # ledger from persisted case/pause/work rows.  It never reads the current
    # calendar version for an existing case; each CaseRecord carries its
    # acceptance-time calendar version id.
    class SlaCalculator
      MAX_HORIZON_SPAN_SECONDS = 100 * 366 * 24 * 60 * 60

      attr_reader :registry, :database

      def initialize(registry, database)
        @registry = registry
        @database = database
      end

      def calendar_for(case_record)
        registry.fetch(case_record.calendar_version_id)
      end

      # Deadline promised at intake, before any later pause is known.
      def original_promised_deadline(case_record)
        schedule(case_record, case_record.required_seconds, []).deadline_epoch
      end

      # Deadline after applying the case's merged pause intervals to the same
      # acceptance calendar snapshot.  Overlapping/repeated pause rows are
      # unioned before scheduling.
      def pause_adjusted_deadline(case_record)
        blocked = database.pause_intervals_for_case(case_record.id)
        schedule(case_record, case_record.required_seconds, blocked).deadline_epoch
      end

      def completed_work_seconds(case_record)
        total = 0
        database.work_segments_for_case(case_record.id).each do |segment|
          # A work segment overlapping a pause is not effective work.
          effective_pieces = Interval.subtract(
            [segment.interval],
            database.pause_intervals_for_case(case_record.id)
          )
          effective_pieces.each do |piece|
            calendar = calendar_for(case_record)
            calendar.query(piece.start_epoch, piece.end_epoch).intervals.each do |work_window|
              overlap = piece.intersection(work_window)
              total += overlap.duration_seconds if overlap
            end
          end
        end
        total
      end

      def remaining_work_seconds(case_record)
        [case_record.required_seconds - completed_work_seconds(case_record), 0].max
      end

      def resumed_at_epoch(case_record)
        ends = database.pauses_for_case(case_record.id).map(&:end_epoch)
        ends.empty? ? case_record.accepted_epoch : ends.max
      end

      # Project the remaining work from the latest resume instant through the
      # same frozen calendar.  This is the "remaining time after recovery"
      # value stored on the review page.
      def resume_projected_deadline(case_record)
        remaining = remaining_work_seconds(case_record)
        return resumed_at_epoch(case_record) if remaining.zero?

        schedule_from(calendar_for(case_record), resumed_at_epoch(case_record), remaining, []).deadline_epoch
      end

      def audit_case(case_record)
        calendar = calendar_for(case_record)
        original_epoch = original_promised_deadline(case_record)
        adjusted_epoch = pause_adjusted_deadline(case_record)
        resumed_epoch = resumed_at_epoch(case_record)
        completed = completed_work_seconds(case_record)
        remaining = remaining_work_seconds(case_record)
        resume_deadline_epoch = resume_projected_deadline(case_record)

        pause_records = database.pauses_for_case(case_record.id)
        merged = database.pause_intervals_for_case(case_record.id)
        record_duration = pause_records.inject(0) { |sum, pause| sum + pause.interval.duration_seconds }
        merged_duration = merged.inject(0) { |sum, interval| sum + interval.duration_seconds }
        other_pauses = database.pauses.reject { |pause| pause.case_id == case_record.id }
        other_duration = other_pauses.inject(0) { |sum, pause| sum + pause.interval.duration_seconds }

        {
          'case_id' => case_record.id,
          'user_id' => case_record.user_id,
          'calendar_version_id' => calendar.id,
          'calendar_time_zone' => calendar.time_zone_name,
          'accepted_at' => TimeConversion.iso(case_record.accepted_epoch),
          'accepted_epoch' => case_record.accepted_epoch,
          'required_work_seconds' => case_record.required_seconds,
          'original_promised_deadline_at' => TimeConversion.iso(original_epoch),
          'original_promised_deadline_epoch' => original_epoch,
          'pause_adjusted_deadline_at' => TimeConversion.iso(adjusted_epoch),
          'pause_adjusted_deadline_epoch' => adjusted_epoch,
          'deadline_extension_seconds' => adjusted_epoch - original_epoch,
          'resumed_at' => TimeConversion.iso(resumed_epoch),
          'resumed_epoch' => resumed_epoch,
          'completed_work_seconds' => completed,
          'remaining_work_seconds' => remaining,
          'resume_projected_deadline_at' => TimeConversion.iso(resume_deadline_epoch),
          'resume_projected_deadline_epoch' => resume_deadline_epoch,
          'effective_deadline_at' => TimeConversion.iso(adjusted_epoch),
          'effective_deadline_epoch' => adjusted_epoch,
          'ledger_consistent' => adjusted_epoch == resume_deadline_epoch,
          'logical_pause_rounds' => pause_records.map(&:round).uniq.sort,
          'pause_ids' => pause_records.map(&:id),
          'pause_record_duration_seconds' => record_duration,
          'merged_pause_duration_seconds' => merged_duration,
          'merged_pause_intervals' => merged.map(&:to_h),
          'overlapping_repeated_seconds' => [record_duration - merged_duration, 0].max,
          'other_case_pause_ids_excluded' => other_pauses.map(&:id),
          'other_case_pause_duration_seconds_excluded' => other_duration
        }
      end

      private

      def schedule(case_record, required_seconds, blocked_intervals)
        schedule_from(calendar_for(case_record), case_record.accepted_epoch, required_seconds, blocked_intervals)
      end

      # Expand the calendar in exponentially wider windows until the interval
      # scheduler can consume the budget.  Normal cases finish in the first
      # one-day window; long multi-year ranges are handled by CalendarVersion's
      # interval expansion rather than minute-by-minute loops.
      def schedule_from(calendar, start_epoch, required_seconds, blocked_intervals)
        span_seconds = 86_400
        loop do
          result =
            begin
              intervals = calendar.query(Time.at(start_epoch), Time.at(start_epoch + span_seconds)).intervals
              available = Interval.subtract(intervals, blocked_intervals)
              WorkScheduler.schedule(start_epoch, required_seconds, available)
            rescue InsufficientWorkIntervals
              nil
            end
          return result if result

          span_seconds *= 2
          raise InsufficientWorkIntervals, 'calendar horizon exhausted while scheduling work' if span_seconds > MAX_HORIZON_SPAN_SECONDS
        end
      end
    end
  end
end
