module Flipper
  module Pilot
    # Public: A confirmed duty combination: the participants who are allowed
    # to run a joint (shared) tour together during a specific shift.
    #
    # A combo normalizes the participants it was confirmed with so that:
    #
    #   * duplicate participants collapse into a single entry ("组内重复");
    #   * an empty participant list is represented explicitly and never matches
    #     an actor gate ("空名单");
    #   * every decision can be traced back to the exact participants and the
    #     shift that were in effect when the combo was confirmed.
    class DutyCombo
      attr_reader :shift, :participants

      # Public: Build a combo.
      #
      # shift - any object responding to #to_s that identifies the shift
      #         (e.g. "2026-12-12/morning").
      # participants - zero or more participant identifiers (objects with
      #         flipper_id, or plain Strings/Symbols). Duplicates and nils are
      #         removed while preserving first-seen order.
      def initialize(shift, participants = [])
        raise ArgumentError, "shift is required" if shift.nil? || shift.to_s.empty?

        @shift = shift
        @participants = normalize(participants)
      end

      # Public: True when the combo has no confirmed participants. An empty
      # roster can never pass a joint eligibility check.
      def empty?
        @participants.empty?
      end

      # Public: Number of distinct, effective participants.
      def size
        @participants.size
      end

      # Public: The flipper_id values used in the actual eligibility check.
      def participant_ids
        @participants.map(&:flipper_id)
      end

      # Public: True when every given participant id is part of this combo.
      def covers?(ids)
        ids = Array(ids).map(&:to_s)
        return false if ids.empty?

        ids.all? { |id| participant_ids.include?(id) }
      end

      # Public: Two combos are equal when they share a shift and participants.
      def ==(other)
        other.class == self.class &&
          shift.to_s == other.shift.to_s &&
          participant_ids == other.participant_ids
      end
      alias_method :eql?, :==

      def hash
        [shift.to_s, participant_ids].hash
      end

      def inspect
        "#<#{self.class.name} shift=#{shift.inspect} participants=#{participant_ids.inspect}>"
      end

      private

      def normalize(participants)
        seen = {}
        Array(participants).each_with_object([]) do |participant, result|
          next if participant.nil?

          actor = Flipper::Types::Actor.wrap(participant)
          next if seen.key?(actor.value)

          seen[actor.value] = true
          result << actor
        end
      end
    end
  end
end
