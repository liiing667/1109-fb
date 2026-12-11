module Flipper
  module Pilot
    # Public: A request to run a tour, either as a normal single-person task or
    # as a joint pilot tour.
    #
    # The request only records what the applicant submitted; it never decides
    # eligibility itself. The current participants/shift are resolved by the
    # service that processes it, which keeps stale application data from
    # authorizing a combination that is no longer valid.
    class TourRequest
      STATUSES = [:pending, :approved, :rejected, :dispatched].freeze

      attr_reader :id, :kind, :shift, :participants, :status, :reason,
                  :checked_participant_ids, :checked_shift

      # Public: Build a request.
      #
      # id - unique work-order id. Work orders are idempotent: processing the
      #      same id twice returns the stored result instead of re-dispatching.
      # kind - :single for a normal task, :joint for a shared pilot tour.
      # shift - the shift the applicant asked to work.
      # participants - the participant ids/objects submitted on the request.
      def initialize(id:, kind:, shift:, participants: [])
        raise ArgumentError, "id is required" if id.nil? || id.to_s.empty?
        unless [:single, :joint].include?(kind)
          raise ArgumentError, "kind must be :single or :joint"
        end

        @id = id.to_s
        @kind = kind
        @shift = shift
        @participants = Array(participants).map(&:to_s)
        @status = :pending
        @reason = nil
        @checked_participant_ids = nil
        @checked_shift = nil
      end

      def single?
        kind == :single
      end

      def joint?
        kind == :joint
      end

      def pending?
        status == :pending
      end

      # Internal: Record the decision made for this request, including exactly
      # which participants and shift were evaluated, so every decision is
      # traceable to its effective inputs.
      def decide(status, reason:, participant_ids:, shift:)
        raise ArgumentError, "unknown status #{status.inspect}" unless STATUSES.include?(status)

        @status = status
        @reason = reason
        @checked_participant_ids = participant_ids.map(&:to_s)
        @checked_shift = shift
        self
      end

      # Internal: Mark a previously approved request as dispatched to the
      # business side. Rejected requests are never dispatched.
      def mark_dispatched!
        raise "only approved requests can be dispatched" unless status == :approved

        @status = :dispatched
        self
      end

      def dispatched?
        status == :dispatched
      end

      def approved?
        status == :approved || dispatched?
      end

      def rejected?
        status == :rejected
      end
    end
  end
end
