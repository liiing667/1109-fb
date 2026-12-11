# frozen_string_literal: true

require "monitor"

module Dry
  module Transaction
    # A small, bounded memo store for confirmed observations.
    #
    # A tee may be used to publish metrics or notifications. Once such an
    # observation has succeeded for an input, repeated calls can reuse it
    # instead of invoking the side effect again. The store is bounded so a
    # long-lived transaction cannot retain an unbounded history.
    #
    # @api private
    class Memoizer
      Entry = Struct.new(:value, :created_at)

      attr_reader :max_entries

      def initialize(max_entries: 256)
        @max_entries = Integer(max_entries)
        @max_entries = 1 if @max_entries < 1
        @entries = {}
        @monitor = Monitor.new
      end

      # Returns [hit, value]. The block is invoked only on a miss and only its
      # successful value is retained.
      def fetch(key, cache_if: nil)
        @monitor.synchronize do
          if @entries.key?(key)
            entry = @entries.delete(key)
            @entries[key] = entry
            return [true, entry.value]
          end

          value = yield
          if cache_if.nil? || cache_if.call(value)
            @entries[key] = Entry.new(value, monotonic)
            prune
          end
          [false, value]
        end
      end

      # Removes a value that was not confirmed. This is useful when the
      # operation failed after the entry was created.
      def delete(key)
        @monitor.synchronize { @entries.delete(key) }
      end

      def size
        @monitor.synchronize { @entries.size }
      end

      def clear
        @monitor.synchronize { @entries.clear }
      end

      private

      def prune
        @entries.shift while @entries.size > max_entries
      end

      def monotonic
        Process.clock_gettime(Process::CLOCK_MONOTONIC)
      end
    end
  end
end
