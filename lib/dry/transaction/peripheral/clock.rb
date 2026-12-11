# frozen_string_literal: true

module Dry
  module Transaction
    module Peripheral
      # Monotonic clock used for attempt duration and retention expiry.
      #
      # Tests can replace this with {Manual}; no background timer or wall-clock
      # dependency is required by the coordinator.
      class Clock
        def now_monotonic
          Process.clock_gettime(Process::CLOCK_MONOTONIC)
        end

        def now_wall
          Time.now
        end
      end

      # Deterministic clock for callback ordering and TTL tests.
      class ManualClock < Clock
        attr_accessor :current

        def initialize(start: 1_000.0)
          @current = start.to_f
        end

        def now_monotonic
          @current
        end

        def advance(seconds)
          @current += seconds.to_f
          self
        end

        alias tick advance
      end
    end
  end
end
