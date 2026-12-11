require 'set'

module Flipper
  module Pilot
    # Public: The business-side sink that receives work orders the pilot has
    # actually approved. It records every dispatch so tests can assert that
    # requests rejected by the pilot never leak to the business side, and that
    # an already processed work order is not dispatched twice.
    class Dispatcher
      attr_reader :dispatches

      def initialize
        @dispatches = []
        @dispatched_ids = Set.new
      end

      # Public: Dispatch an approved request.
      #
      # Returns the dispatch record, or nil when the work order was already
      # dispatched (idempotent processing).
      def dispatch(request)
        return nil if @dispatched_ids.include?(request.id)

        record = {
          id: request.id,
          kind: request.kind,
          shift: request.checked_shift,
          participant_ids: request.checked_participant_ids.dup,
        }
        @dispatches << record
        @dispatched_ids << request.id
        request.mark_dispatched!
        record
      end

      # Public: True when a work order id has already reached the business.
      def dispatched?(id)
        @dispatched_ids.include?(id.to_s)
      end

      def reset
        @dispatches.clear
        @dispatched_ids.clear
      end
    end
  end
end
