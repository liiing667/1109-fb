# frozen_string_literal: true

module Dry
  module Transaction
    class InvalidStepError < ArgumentError
      def initialize(step_name)
        super("step +`#{step_name}`+ must respond to `#call`")
      end
    end

    class MissingStepError < ArgumentError
      def initialize(step_name)
        super("Definition for step +`#{step_name}`+ is missing")
      end
    end

    class InvalidResultError < ArgumentError
      def initialize(step_name)
        super("step +#{step_name}+ must return a Result object")
      end
    end

    class MissingCatchListError < ArgumentError
      def initialize(step_name)
        super("step +#{step_name}+ requires one or more exception classes provided via +catch:+")
      end
    end

    # Raised when a step exceeds its configured execution budget.
    #
    # Required steps turn this into a transaction failure. Optional steps
    # record a timed-out receipt and let the main transaction continue.
    class StepTimeoutError < StandardError
      attr_reader :step_name
      attr_reader :timeout

      def initialize(step_name, timeout)
        @step_name = step_name
        @timeout = timeout
        super("step +#{step_name}+ timed out after #{timeout}s")
      end
    end
  end
end
