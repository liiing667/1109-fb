# frozen_string_literal: true

module BusinessTime
  # Calculates business time against the effective duty intervals of the
  # configured calendar.
  #
  # Intervals are materialized as real instants in the time zone carried by
  # the input.  Consequently a local day containing a DST transition has the
  # same number of real seconds as the clock calendar says; repeated wall
  # hours are counted once and skipped wall hours are not counted.  Long
  # spans are traversed interval by interval rather than minute/hour by hour.
  class Calendar
    DAY_NAMES = %w[Sun Mon Tue Wed Thu Fri Sat].freeze

    Interval = Struct.new(:date, :start_at, :finish_at) do
      def seconds
        finish_at.to_i - start_at.to_i
      end
    end

    class << self
      def duration_between(start_at, finish_at, options = {})
        new(options).duration_between(start_at, finish_at)
      end

      def advance(time, seconds, direction, options = {})
        new(options).advance_time(time, seconds, direction)
      end

      def align_forward(time, options = {})
        new(options).align_forward(time)
      end

      def align_backward(time, options = {})
        new(options).align_backward(time)
      end
    end

    def initialize(options = {})
      @options = options || {}
    end

    # Returns the number of business seconds in the intersection of
    # +[start_at, finish_at]+ with all effective duty intervals.
    def duration_between(start_at, finish_at)
      return 0 if start_at.nil? || finish_at.nil?

      start_epoch = start_at.to_i
      finish_epoch = finish_at.to_i
      return 0 if finish_epoch <= start_epoch

      total = 0
      each_interval(start_at.to_date, finish_at.to_date, start_at) do |interval|
        overlap_start = [interval.start_at.to_i, start_epoch].max
        overlap_finish = [interval.finish_at.to_i, finish_epoch].min
        total += overlap_finish - overlap_start if overlap_finish > overlap_start
      end

      total
    end

    # Moves +time+ forward or backward by +amount+ business seconds.  The
    # caller is responsible for rolling an out-of-hours endpoint to the
    # nearest configured interval boundary, matching the historical
    # +BusinessHours#after/before+ conventions.
    def advance_time(time, amount, direction)
      return time if amount.zero?
      raise ArgumentError, "business duration must be non-negative" if amount < 0

      case direction
      when :forward
        advance_forward(time, amount)
      when :backward
        advance_backward(time, amount)
      else
        raise ArgumentError, "unknown direction: #{direction.inspect}"
      end
    end

    # Aligns a time to the next point inside/at the start of an effective
    # interval.  Intervals beginning on the previous date are considered so
    # overnight duty shifts are handled correctly after midnight.
    def align_forward(time)
      date = time.to_date - 1
      0.upto(36_500) do |offset|
        current_date = date + offset
        interval = interval_for(current_date, time)
        next unless interval

        if time.to_i < interval.start_at.to_i
          return interval.start_at
        elsif time.to_i < interval.finish_at.to_i
          return time
        end
      end
      raise ArgumentError, 'no future business interval is configured'
    end

    # Aligns a time to the current interval or the end of the nearest previous
    # effective interval.
    def align_backward(time)
      date = time.to_date
      0.upto(36_500) do |offset|
        current_date = date - offset
        interval = interval_for(current_date, time)
        next unless interval

        if time.to_i > interval.finish_at.to_i
          return interval.finish_at
        elsif time.to_i >= interval.start_at.to_i
          return time
        end
      end
      raise ArgumentError, 'no previous business interval is configured'
    end

    private

    def advance_forward(time, remaining)
      cursor = time
      date = time.to_date

      while remaining > 0
        interval = interval_for(date, cursor)

        if interval.nil? || interval.finish_at.to_i <= cursor.to_i
          date += 1
          next
        end

        cursor = interval.start_at if interval.start_at.to_i > cursor.to_i
        capacity = interval.finish_at.to_i - cursor.to_i

        if remaining < capacity
          return cursor + remaining
        elsif remaining == capacity
          return interval.finish_at
        end

        remaining -= capacity
        cursor = interval.finish_at
        date += 1
      end

      cursor
    end

    def advance_backward(time, remaining)
      cursor = time
      date = time.to_date

      while remaining > 0
        interval = interval_for(date, cursor)

        if interval.nil? || interval.start_at.to_i >= cursor.to_i
          date -= 1
          next
        end

        cursor = interval.finish_at if interval.finish_at.to_i < cursor.to_i
        capacity = cursor.to_i - interval.start_at.to_i

        if remaining < capacity
          return cursor - remaining
        elsif remaining == capacity
          return interval.start_at
        end

        remaining -= capacity
        cursor = interval.start_at
        date -= 1
      end

      cursor
    end

    def each_interval(start_date, finish_date, reference)
      date = start_date
      while date <= finish_date
        interval = interval_for(date, reference)
        yield interval if interval
        date += 1
      end
    end

    def interval_for(date, reference)
      return nil unless date.workday?(@options)

      open_point, close_point, crosses_midnight = duty_bounds(date)
      start_at = wall_time(reference, date, open_point)
      finish_date = crosses_midnight ? date + 1 : date
      finish_at = wall_time(reference, finish_date, close_point)

      Interval.new(
        date,
        start_at,
        finish_at
      )
    end

    def duty_bounds(date)
      day_key = DAY_NAMES[date.wday].downcase.to_sym
      configured = BusinessTime::Config.work_hours[day_key] ||
                   BusinessTime::Config.work_hours[day_key.to_s]

      if configured.is_a?(Array) && configured.length >= 2
        open_point = configured[0]
        close_point = configured[1]
        all_day = zero_midnight?(open_point) && zero_midnight?(close_point)
        crosses_midnight = all_day || close_point < open_point
        return [open_point, close_point, crosses_midnight]
      end

      [
        BusinessTime::Config.beginning_of_workday(date),
        BusinessTime::Config.end_of_workday(date),
        false
      ]
    end

    def zero_midnight?(point)
      point.respond_to?(:hour) && point.hour.zero? &&
        point.min.zero? && point.sec.zero?
    end

    def wall_time(reference, date, point)
      target_date = date.respond_to?(:to_date) ? date.to_date : date
      reference.change(
        year: target_date.year,
        month: target_date.month,
        day: target_date.day,
        hour: point.hour,
        min: point.min,
        sec: point.sec
      )
    end
  end
end
