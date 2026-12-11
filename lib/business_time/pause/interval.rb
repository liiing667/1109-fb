module BusinessTime
  module Pause
    class InsufficientWorkIntervals < StandardError; end

    # A half-open absolute interval [start_epoch, end_epoch).  Storing epochs
    # makes overlap, union and subtraction DST-safe.
    class Interval
      attr_reader :start_epoch, :end_epoch

      def initialize(start_time, end_time)
        @start_epoch = TimeConversion.epoch(start_time)
        @end_epoch = TimeConversion.epoch(end_time)
        raise ArgumentError, "interval ends before it starts: #{@start_epoch}..#{@end_epoch}" if @end_epoch < @start_epoch
      end

      def duration_seconds
        @end_epoch - @start_epoch
      end

      def include_epoch?(epoch)
        epoch = TimeConversion.epoch(epoch)
        @start_epoch <= epoch && epoch < @end_epoch
      end

      def overlap?(other)
        other = coerce(other)
        @start_epoch < other.end_epoch && other.start_epoch < @end_epoch
      end

      def intersection(other)
        other = coerce(other)
        start_at = [@start_epoch, other.start_epoch].max
        end_at = [@end_epoch, other.end_epoch].min
        return nil if end_at <= start_at
        Interval.new(start_at, end_at)
      end

      def to_h
        {
          'start_at' => TimeConversion.iso(@start_epoch),
          'end_at' => TimeConversion.iso(@end_epoch),
          'start_epoch' => @start_epoch,
          'end_epoch' => @end_epoch,
          'duration_seconds' => duration_seconds
        }
      end

      def self.from_h(hash)
        new(hash['start_at'] || hash['start_epoch'], hash['end_at'] || hash['end_epoch'])
      end

      # Merge touching and overlapping intervals.  Repeated deliveries of the
      # same pause therefore contribute their union exactly once.
      def self.union(intervals)
        raw = Array(intervals).map do |interval|
          interval = coerce(interval)
          [interval.start_epoch, interval.end_epoch]
        end
        raw.reject! { |start_at, end_at| end_at <= start_at }
        raw.sort_by!(&:first)

        merged = []
        raw.each do |start_at, end_at|
          if merged.empty? || start_at > merged.last[1]
            merged << [start_at, end_at]
          elsif end_at > merged.last[1]
            merged.last[1] = end_at
          end
        end
        merged.map { |start_at, end_at| new(start_at, end_at) }
      end

      # Remove blocked intervals (pauses or calendar exceptions) from available
      # work intervals.  The result remains a list of absolute, non-overlapping
      # pieces suitable for consuming a work-time budget.
      def self.subtract(available_intervals, blocked_intervals)
        blocks = union(blocked_intervals)
        pieces = []

        Array(available_intervals).each do |source_value|
          source = coerce(source_value)
          cursor = source.start_epoch

          blocks.each do |block|
            next if block.end_epoch <= cursor || block.start_epoch >= source.end_epoch

            if block.start_epoch > cursor
              pieces << new(cursor, [block.start_epoch, source.end_epoch].min)
            end
            cursor = [cursor, block.end_epoch].max
            break if cursor >= source.end_epoch
          end

          pieces << new(cursor, source.end_epoch) if cursor < source.end_epoch
        end

        union(pieces)
      end

      def self.coerce(value)
        return value if value.is_a?(Interval)
        if value.is_a?(Array)
          new(value.first, value.last)
        elsif value.respond_to?(:fetch)
          new(value['start_at'] || value[:start_at] || value['start_epoch'],
              value['end_at'] || value[:end_at] || value['end_epoch'])
        else
          raise ArgumentError, "cannot coerce #{value.inspect} into Interval"
        end
      end
    end

    # Consume a required number of work seconds across interval pieces.  The
    # cursor is an absolute instant; gaps between pieces are calendar/non-work
    # or blocked time and are never counted as work.
    class WorkScheduler
      UsedSegment = Struct.new(:interval_start, :interval_end, :cursor, :consumed_seconds)
      ScheduleResult = Struct.new(:deadline_epoch, :used_segments)

      def self.schedule(start_time, required_seconds, intervals)
        start_epoch = TimeConversion.epoch(start_time)
        remaining = required_seconds.to_i
        raise ArgumentError, 'required work time must be positive' if remaining <= 0

        used = []
        Array(intervals).each do |interval|
          interval = Interval.coerce(interval)
          next if interval.end_epoch <= start_epoch

          cursor = [interval.start_epoch, start_epoch].max
          next if cursor >= interval.end_epoch

          available_seconds = interval.end_epoch - cursor
          consumed = [remaining, available_seconds].min
          used << UsedSegment.new(interval.start_epoch, interval.end_epoch, cursor, consumed)
          remaining -= consumed

          if remaining.zero?
            return ScheduleResult.new(cursor + consumed, used)
          end
        end

        raise InsufficientWorkIntervals,
              "only #{required_seconds - remaining} of #{required_seconds} work seconds could be scheduled"
      end
    end
  end
end
