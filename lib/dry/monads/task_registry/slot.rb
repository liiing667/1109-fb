# frozen_string_literal: true

module Dry
  module Monads
    class TaskRegistry
      # A single entry of a {TaskRegistry}. A slot keeps the application
      # order (its key), the current lifecycle {#status} and, once the work
      # reaches a terminal state, the business {#result}.
      #
      # Terminal states (`:success`, `:failure`, `:cancelled`) are sticky:
      # looking at a slot again never re-runs the underlying work.
      #
      # @api public
      class Slot
        # Lifecycle states, in the order a slot normally moves through them.
        STATES = %i[pending running success failure cancelled].freeze

        # States from which no further transition is possible.
        TERMINAL_STATES = %i[success failure cancelled].freeze

        # @return [Object] the key the task was registered under
        attr_reader :key

        # @api private
        attr_reader :cancellation

        # @api private
        def initialize(key, work = nil, external: false)
          @key = key
          @work = work
          @external = external
          @cancellation = Cancellation.new
          @mutex = ::Mutex.new
          @condition = ::ConditionVariable.new
          @status = :pending
          @result = nil
        end

        # @return [Symbol] one of {STATES}
        def status
          @mutex.synchronize { @status }
        end

        # @return [Boolean]
        def pending? = status.equal?(:pending)

        # @return [Boolean]
        def running? = status.equal?(:running)

        # @return [Boolean]
        def complete? = TERMINAL_STATES.include?(status)

        alias_method :terminal?, :complete?

        # @return [Boolean] true when the slot holds a successful business result
        def success? = status.equal?(:success)

        # @return [Boolean]
        def failure? = status.equal?(:failure)

        # @return [Boolean]
        def cancelled? = status.equal?(:cancelled)

        # Whether the work was provided as an already-running {Task},
        # meaning the registry does not account for it when scheduling.
        #
        # @api private
        def external? = @external

        # Blocks until the slot reaches a terminal state (or the timeout
        # elapses) and returns whether it is terminal now.
        #
        # @param timeout [Numeric, nil]
        # @return [Boolean]
        def wait(timeout = nil)
          deadline = timeout && ::Process.clock_gettime(::Process::CLOCK_MONOTONIC) + timeout

          @mutex.synchronize do
            until TERMINAL_STATES.include?(@status)
              remaining = deadline && deadline - ::Process.clock_gettime(::Process::CLOCK_MONOTONIC)
              break if remaining && remaining <= 0

              @condition.wait(@mutex, remaining)
            end
            TERMINAL_STATES.include?(@status)
          end
        end

        # The business result. Blocks until the slot is terminal.
        #
        # @return [Dry::Monads::Result]
        def result
          wait
          @mutex.synchronize { @result }
        end

        # Like {#result} but raises the underlying exception instead of
        # returning a Failure for failed or cancelled slots.
        #
        # @return [Object] the unwrapped successful value
        def value!
          outcome = result
          return outcome.value! if outcome.success?

          raise outcome.failure
        end

        # Blocks for a terminal state and converts the current state into
        # a Result. Non-terminal states on timeout become a Failure carrying
        # the status symbol.
        #
        # @param timeout [Numeric, nil]
        # @return [Dry::Monads::Result]
        def to_result(timeout = nil)
          if wait(timeout)
            result
          else
            Result::Failure.new(status)
          end
        end

        # @api private
        # Transitions the slot to `:running`. No-op for external tasks,
        # which start running before they are registered.
        def run!
          @mutex.synchronize do
            return unless @status.equal?(:pending)

            @status = :running
            @condition.broadcast
          end
        end

        # @api private
        # Stores a terminal business result. Returns false when the slot
        # was already terminal, so the work is effectively run once.
        def finish!(outcome)
          @mutex.synchronize do
            return false if TERMINAL_STATES.include?(@status)

            @result = outcome
            @status = outcome.success? ? :success : :failure
            @condition.broadcast
            true
          end
        end

        # @api private
        # Marks a pending or running slot as cancelled. A slot that already
        # produced a business result keeps that result.
        def cancel!
          @cancellation.cancel

          @mutex.synchronize do
            return false if TERMINAL_STATES.include?(@status)

            @result = Result::Failure.new(CancelledError.new(@key))
            @status = :cancelled
            @condition.broadcast
            true
          end
        end

        # @api private
        def invoke
          @work.call(@cancellation)
        end

        # @return [Hash{Object => Symbol}]
        def to_h
          { key: key, status: status }
        end

        # @return [String]
        def inspect
          "#<#{self.class.name} key=#{key.inspect} status=#{status}>"
        end

        alias_method :to_s, :inspect
      end
    end
  end
end
