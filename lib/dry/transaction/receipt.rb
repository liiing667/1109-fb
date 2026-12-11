# frozen_string_literal: true

module Dry
  module Transaction
    # The evidence for a single step invocation.
    #
    # A receipt deliberately keeps the configured policy (required/optional)
    # separate from the observed terminal state. An optional side effect may
    # have timed out while the main transaction still succeeded; that fact is
    # recorded here without changing the transaction's public result.
    #
    # @api public
    class Receipt
      attr_reader :step_name
      attr_reader :run_id
      attr_reader :policy
      attr_reader :status
      attr_reader :input
      attr_reader :call_args
      attr_reader :output
      attr_reader :error
      attr_reader :timeout
      attr_reader :duration
      attr_reader :started_at
      attr_reader :finished_at

      def initialize(step_name:, policy:, input:, timeout: nil, run_id: nil, call_args: [])
        @step_name = step_name
        @run_id = run_id
        @policy = policy
        @input = input
        @call_args = call_args
        @timeout = timeout
        @status = :started
        @reused = false
        @started_at = monotonic
        @finished_at = nil
        @duration = nil
      end

      def start
        @started_at ||= monotonic
        self
      end

      def finish(result)
        @finished_at = monotonic
        @duration = @finished_at - @started_at
        @output = result
        @status = result.success? ? :succeeded : :failed
        @error = result.failure if result.respond_to?(:failure?) && result.failure?
        self
      end

      def timed_out!(exception)
        @finished_at = monotonic
        @duration = @finished_at - @started_at
        @status = :timed_out
        @error = exception
        self
      end

      def reused!(value = nil)
        @finished_at = monotonic
        @duration = @finished_at - @started_at
        @status = :succeeded
        @output = value
        @reused = true
        self
      end

      def required?
        policy == :required
      end
      alias step step_name

      def optional?
        !required?
      end

      def succeeded?
        status == :succeeded
      end
      alias success? succeeded?

      def failed?
        status == :failed
      end
      alias failure? failed?

      def timed_out?
        status == :timed_out
      end
      alias timeout? timed_out?

      def started?
        status == :started
      end

      def reused?
        @reused
      end

      # Whether this invocation actually called the operation. A cache hit is
      # still evidence of a confirmed observation, but it is not a new trigger.
      def invoked?
        !reused?
      end

      # A terminal result is one that can no longer change on its own. Required
      # and optional steps share terminality, but only required steps are
      # confirmations of the business result.
      def terminal?
        !started?
      end

      def confirmed?
        required? && succeeded? && terminal?
      end

      # Optional failures/timeouts are independently actionable observations,
      # not terminal failures of the main transaction.
      def actionable?
        (failed? || timed_out?) && terminal?
      end

      def terminal_state
        return :pending unless terminal?
        return :confirmed if confirmed?
        return :observed if optional? && succeeded?
        return :ignored_failure if optional? && failed?
        return :ignored_timeout if optional? && timed_out?

        failed? ? :failed : :timed_out
      end

      def to_h
        {
          step_name: step_name,
          run_id: run_id,
          policy: policy,
          status: status,
          terminal_state: terminal_state,
          required: required?,
          invoked: invoked?,
          reused: reused?,
          timeout: timeout,
          duration: duration,
          input: input,
          call_args: call_args,
          output: output,
          error: error
        }
      end

      def [](key)
        to_h[key]
      end

      private

      def monotonic
        Process.clock_gettime(Process::CLOCK_MONOTONIC)
      end
    end
  end
end
