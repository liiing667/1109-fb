# frozen_string_literal: true

module Dry
  module Transaction
    module Peripheral
      # Base class for peripheral stage coordination errors.
      class Error < StandardError; end

      # Raised when a callback or retry refers to a round that has not been
      # opened by the coordinator.
      class RoundNotFoundError < Error
        attr_reader :round_id

        def initialize(round_id)
          @round_id = round_id
          super("Peripheral round not found: #{round_id.inspect}")
        end
      end

      # Raised when the same round is opened twice with an explicit id.
      class RoundAlreadyExistsError < Error
        attr_reader :round_id

        def initialize(round_id)
          @round_id = round_id
          super("Peripheral round already exists: #{round_id.inspect}")
        end
      end

      # Raised when a retry is requested for a round that is not in a failed,
      # retryable state.
      class RetryNotAllowedError < Error
        attr_reader :round_id, :status

        def initialize(round_id, status)
          @round_id = round_id
          @status = status
          super("Round #{round_id.inspect} is not retryable (status=#{status.inspect})")
        end
      end

      # A successful transaction result did not contain a real, confirmed
      # external/business receipt. The coordinator never invents one.
      class UnconfirmedActionError < Error
        attr_reader :round_id, :generation

        def initialize(round_id, generation, detail = nil)
          @round_id = round_id
          @generation = generation
          super(
            "Round #{round_id.inspect} attempt #{generation} completed without " \
              "a confirmed receipt#{detail ? ": #{detail}" : ""}"
          )
        end
      end

      # The external records describe more than one authoritative outcome for
      # the same business round. Manual reconciliation is required.
      class ReconciliationConflictError < Error
        attr_reader :round_id, :discrepancies

        def initialize(round_id, discrepancies)
          @round_id = round_id
          @discrepancies = discrepancies
          super("Round #{round_id.inspect} has conflicting external records")
        end
      end
    end
  end
end
