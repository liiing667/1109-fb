require 'time'

module BusinessTime
  module Pause
    # All interval arithmetic uses absolute Unix epochs.  Wall-clock labels are
    # only used when expanding a versioned calendar in its recorded time zone,
    # so a repeated or skipped wall hour cannot change elapsed work time.
    module TimeConversion
      module_function

      def epoch(value)
        return value.to_i if value.is_a?(Time)
        return value.to_i if value.is_a?(Numeric)
        return Time.parse(value.to_s).to_i if value.is_a?(String)
        return value.respond_to?(:to_i) ? value.to_i : raise(ArgumentError, "invalid time: #{value.inspect}")
      end

      def iso(epoch_value)
        Time.at(epoch_value.to_i).utc.iso8601
      end

      def local_iso(epoch_value, time_zone)
        time_zone.at(epoch_value.to_i).iso8601
      rescue StandardError
        iso(epoch_value)
      end
    end
  end
end
