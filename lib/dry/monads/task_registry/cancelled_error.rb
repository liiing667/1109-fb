# frozen_string_literal: true

module Dry
  module Monads
    class TaskRegistry
      # Raised (or wrapped into a Failure) when a task is cancelled
      # before it had a chance to produce a business result.
      #
      # @api public
      class CancelledError < ::StandardError
        # @return [Object] the key the cancelled task was registered under
        attr_reader :key

        # @param key [Object]
        def initialize(key)
          @key = key
          super("task #{key.inspect} was cancelled")
        end
      end
    end
  end
end
