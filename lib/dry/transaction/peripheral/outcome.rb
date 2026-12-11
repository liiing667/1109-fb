# frozen_string_literal: true

module Dry
  module Transaction
    module Peripheral
      # Immutable-ish result of a coordinator callback or retry.
      class Outcome
        attr_reader :kind
        attr_reader :round
        attr_reader :result
        attr_reader :receipt
        attr_reader :error
        attr_reader :event
        attr_reader :reason
        attr_reader :details

        def initialize(kind:, round:, result: nil, receipt: nil, error: nil,
                       event: nil, reason: nil, details: nil)
          @kind = kind.to_sym
          @round = round
          @result = result
          @receipt = receipt
          @error = error
          @event = event
          @reason = reason
          @details = details
        end

        def succeeded?
          kind == :succeeded
        end

        def duplicate?
          kind == :duplicate
        end

        def stale?
          kind == :stale
        end

        def canceled?
          kind == :canceled || kind == :cancel_blocked
        end

        def failed?
          %i[failed exception unconfirmed retry_required].include?(kind)
        end

        def accepted?
          !failed? && !stale? && kind != :cancel_blocked
        end

        def to_h
          {
            kind: kind,
            round_id: round&.id,
            generation: round&.generation,
            receipt: receipt&.to_h,
            error: error.respond_to?(:message) ? error.message : error,
            stale: stale?,
            duplicate: duplicate?,
            reason: reason,
            details: details
          }
        end

        def inspect
          "#<#{self.class.name} kind=#{kind.inspect} round=#{round&.id.inspect}>"
        end
      end
    end
  end
end
