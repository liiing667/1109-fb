# frozen_string_literal: true

module Dry
  module Monads
    class TaskRegistry
      # A cooperative cancellation handle passed to running tasks.
      # A task that wants to react to cancellation checks `cancelled?`
      # or blocks on `wait` instead of being killed forcefully.
      #
      # @api public
      class Cancellation
        # @api private
        def initialize
          @mutex = ::Mutex.new
          @condition = ::ConditionVariable.new
          @cancelled = false
        end

        # @return [Boolean]
        def cancelled?
          @mutex.synchronize { @cancelled }
        end

        # Blocks until the task is cancelled or the timeout elapses.
        #
        # @param timeout [Numeric, nil]
        # @return [Boolean] true if the task was cancelled
        def wait(timeout = nil)
          @mutex.synchronize do
            @condition.wait(@mutex, timeout) unless @cancelled
            @cancelled
          end
        end

        # Raises {CancelledError} if the task has been cancelled.
        #
        # @return [void]
        def raise_if_cancelled!(key)
          raise CancelledError, key if cancelled?
        end

        # @api private
        def cancel
          @mutex.synchronize do
            @cancelled = true
            @condition.broadcast
          end
          self
        end
      end
    end
  end
end
