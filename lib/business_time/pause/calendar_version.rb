require 'date'

module BusinessTime
  module Pause
    QueryResult = Struct.new(:intervals, :stats)

    # A versioned duty/work calendar.  Recurring windows are local wall-clock
    # rules interpreted in `time_zone_name`; `closed_intervals` are finite,
    # absolute exceptions (temporary closures, one-off calendar changes).
    #
    # A case stores `id` and keeps using that immutable version.  Publishing a
    # new version therefore changes scheduling only for cases accepted after
    # the new validity interval begins.
    class CalendarVersion
      attr_reader :id, :time_zone_name, :valid_from, :valid_to,
                  :weekly_windows, :closed_dates, :closed_intervals, :note

      def initialize(attributes = {})
        @id = attributes.fetch(:id)
        @time_zone_name = attributes.fetch(:time_zone_name)
        @valid_from = attributes[:valid_from]
        @valid_to = attributes[:valid_to]
        @weekly_windows = normalize_windows(attributes[:weekly_windows] || {})
        @closed_dates = Array(attributes[:closed_dates]).map(&:to_s)
        @closed_intervals = Array(attributes[:closed_intervals])
        @note = attributes[:note].to_s
        @zone = nil
      end

      def zone
        return @zone if @zone
        unless defined?(ActiveSupport::TimeZone)
          raise NotImplementedError, 'ActiveSupport::TimeZone is required for calendar expansion'
        end
        @zone = ActiveSupport::TimeZone[time_zone_name]
        raise ArgumentError, "unknown time zone #{time_zone_name.inspect}" if @zone.nil?
        @zone
      end

      def valid_at?(time)
        epoch = TimeConversion.epoch(time)
        (valid_from.nil? || epoch >= TimeConversion.epoch(valid_from)) &&
          (valid_to.nil? || epoch < TimeConversion.epoch(valid_to))
      end

      def valid_from_epoch
        valid_from.nil? ? nil : TimeConversion.epoch(valid_from)
      end

      # Expand only the recurring windows and exceptions intersecting `range`.
      # Work is O(number of calendar days/windows plus finite exceptions), not
      # O(number of minutes or seconds in a multi-year range).
      def query(range_start, range_end)
        start_epoch = TimeConversion.epoch(range_start)
        end_epoch = TimeConversion.epoch(range_end)
        start_local = zone.at(start_epoch)
        end_local = zone.at(end_epoch)
        start_date = Date.new(start_local.year, start_local.month, start_local.day)
        end_date = Date.new(end_local.year, end_local.month, end_local.day)

        stats = {
          'expanded_days' => 0,
          'window_expansions' => 0,
          'closed_date_skips' => 0,
          'exception_intervals' => closed_intervals.size
        }
        recurring = []
        date = start_date
        while date <= end_date
          stats['expanded_days'] += 1

          if closed_dates.include?(date.iso8601)
            stats['closed_date_skips'] += 1
          else
            Array(weekly_windows[date.wday]).each do |window|
              hour, minute, end_hour, end_minute = window
              begin_at = zone.local(date.year, date.month, date.day, hour, minute, 0).to_i
              finish_at = zone.local(date.year, date.month, date.day, end_hour, end_minute, 0).to_i
              recurring << Interval.new(begin_at, finish_at)
              stats['window_expansions'] += 1
            end
          end

          date += 1
        end

        exceptions = closed_intervals.map { |value| Interval.coerce(value) }
        intervals = Interval.subtract(recurring, exceptions)
        QueryResult.new(intervals, stats)
      end

      def working_intervals(range_start, range_end)
        query(range_start, range_end).intervals
      end

      def to_h
        {
          'id' => id,
          'time_zone_name' => time_zone_name,
          'valid_from' => valid_from.nil? ? nil : TimeConversion.iso(TimeConversion.epoch(valid_from)),
          'valid_to' => valid_to.nil? ? nil : TimeConversion.iso(TimeConversion.epoch(valid_to)),
          'weekly_windows' => weekly_windows.each_with_object({}) do |(day, windows), result|
            result[day.to_s] = Array(windows).map { |window| Array(window) }
          end,
          'closed_dates' => closed_dates,
          'closed_intervals' => closed_intervals.map { |interval| Interval.coerce(interval).to_h },
          'note' => note
        }
      end

      def self.from_h(hash)
        windows = (hash['weekly_windows'] || {}).each_with_object({}) do |(day, values), result|
          result[day.to_i] = Array(values).map { |window| Array(window).map(&:to_i) }
        end
        new(
          id: hash['id'],
          time_zone_name: hash['time_zone_name'],
          valid_from: hash['valid_from'],
          valid_to: hash['valid_to'],
          weekly_windows: windows,
          closed_dates: hash['closed_dates'] || [],
          closed_intervals: (hash['closed_intervals'] || []).map { |item| Interval.from_h(item) },
          note: hash['note']
        )
      end

      private

      def normalize_windows(windows)
        windows.each_with_object({}) do |(day, values), result|
          key = day.is_a?(Symbol) ? Date::DAYNAMES.index(day.to_s.capitalize) : day.to_i
          result[key] = Array(values).map { |window| Array(window) }
        end
      end
    end

    class CalendarRegistry
      attr_reader :versions

      def initialize(versions = [])
        @versions = Array(versions)
      end

      def register(version)
        @versions << version
        self
      end

      def fetch(id)
        version = @versions.find { |candidate| candidate.id == id }
        raise KeyError, "unknown calendar version #{id.inspect}" if version.nil?
        version
      end

      def calendar_for(time)
        matching = @versions.select { |version| version.valid_at?(time) }
        matching.max_by { |version| version.valid_from_epoch || TimeConversion.epoch(time) }
      end

      def to_h
        @versions.map(&:to_h)
      end

      def self.from_h(hash)
        new(Array(hash).map { |item| CalendarVersion.from_h(item) })
      end
    end
  end
end
