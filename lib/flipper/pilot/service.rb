require 'set'
require 'flipper/pilot/duty_combo'
require 'flipper/pilot/tour_request'
require 'flipper/pilot/dispatcher'

module Flipper
  module Pilot
    # Public: Drives the exhibition-hall pilot through the real entry points.
    #
    # The service owns three things the flag itself does not:
    #
    #   1. The *confirmed duty combinations* (Flipper::Pilot::DutyCombo) and the
    #      shift they belong to. A joint tour may only run for a combo that is
    #      confirmed for the request's effective shift.
    #   2. The eligibility check against the live feature flag. Joint checks
    #      use the AND semantics (every participant currently qualifies);
    #      ordinary single-person tasks keep the historical single-actor path.
    #   3. The work-order state machine. Rejected requests never reach the
    #      business dispatcher, and an already processed work order is not
    #      processed twice.
    #
    # Eligibility is always evaluated against the *current* flag state and the
    # participants on the confirmed combo, so a qualification revoked after the
    # application window opened cannot be re-accepted.
    class Service
      # Public: The Flipper DSL/instance used to read feature flags.
      attr_reader :flipper

      # Public: The feature name that gates the joint pilot.
      attr_reader :feature_name

      # Public: The business-side dispatcher approved work orders are sent to.
      attr_reader :dispatcher

      def initialize(flipper:, feature_name: :joint_tour_pilot, dispatcher: Dispatcher.new)
        @flipper = flipper
        @feature_name = feature_name
        @dispatcher = dispatcher
        # shift (String) => Set of DutyCombo
        @combos_by_shift = {}
        # work order id => processed TourRequest
        @processed = {}
      end

      # Public: Register a confirmed duty combination for a shift.
      #
      # Duplicate participants inside the combo collapse (DutyCombo); passing
      # the same combo twice for a shift does not create a second entry.
      #
      # Returns the normalized DutyCombo.
      def confirm_combo(shift, participants)
        combo = DutyCombo.new(shift, participants)
        combos_for(shift).add(combo)
        combo
      end

      # Public: Revoke a previously confirmed qualification/combo for a shift.
      # After this returns, any newly processed request is evaluated against the
      # remaining combos even if an application window was already open.
      #
      # Returns true when a combo was removed, false when it was not present.
      def revoke_combo(shift, participants)
        combo = DutyCombo.new(shift, participants)
        combos_for(shift).delete(combo) ? true : false
      end

      # Public: Confirmed combos for a shift. Returns an empty Set for unknown
      # shifts or shifts whose roster was revoked/never confirmed.
      def combos_for(shift)
        @combos_by_shift[shift.to_s] ||= Set.new
      end

      # Public: Process a tour request through the real entry point.
      #
      # Single requests use the ordinary single-actor check. Joint requests
      # require (a) a confirmed, non-empty duty combo on the request's shift
      # that covers every submitted participant and (b) the flag to be enabled
      # for every participant at check time (AND semantics).
      #
      # Approved requests are dispatched to the business side exactly once.
      # Rejected requests are never dispatched. Processing an already handled
      # work order id returns the stored request without side effects.
      #
      # Returns the TourRequest with its decision recorded.
      def process(request)
        return @processed[request.id] if @processed.key?(request.id)

        participant_ids, approved, reason = evaluate(request)

        if approved
          request.decide(:approved, reason: reason,
                          participant_ids: participant_ids, shift: request.shift)
          dispatcher.dispatch(request)
        else
          request.decide(:rejected, reason: reason,
                          participant_ids: participant_ids, shift: request.shift)
        end

        @processed[request.id] = request
      end

      # Public: True when the work order has already been handled (approved and
      # dispatched, or rejected).
      def processed?(id)
        @processed.key?(id.to_s)
      end

      # Public: The stored decision for a work order id, or nil.
      def result_for(id)
        @processed[id.to_s]
      end

      private

      # Internal: Resolve the effective participants and decide eligibility.
      # Returns [participant_ids, approved, reason].
      def evaluate(request)
        if request.single?
          evaluate_single(request)
        else
          evaluate_joint(request)
        end
      end

      def evaluate_single(request)
        participant_id = request.participants.first
        return [[], false, :no_participant] if participant_id.nil?

        # The common single-person path keeps its original semantics and cost.
        enabled = flipper.enabled?(feature_name, participant_id)
        [[participant_id], enabled, enabled ? :single_actor_enabled : :single_actor_disabled]
      end

      def evaluate_joint(request)
        submitted = request.participants.uniq
        return [[], false, :empty_roster] if submitted.empty?

        combo = matching_combo(request.shift, submitted)
        return [submitted, false, :no_confirmed_combo] if combo.nil?
        return [combo.participant_ids, false, :empty_roster] if combo.empty?

        # Read the flag once for the whole confirmed combination and require
        # every participant to currently qualify (joint/AND semantics).
        enabled = flipper.enabled?(feature_name, *combo.participants, all_actors: true)
        ids = combo.participant_ids
        [ids, enabled, enabled ? :all_participants_enabled : :participant_revoked]
      end

      # Internal: Find the confirmed combo for the shift whose roster is exactly
      # the submitted participants (order independent). A roster copied from an
      # old application version only matches if it is still confirmed now.
      def matching_combo(shift, participant_ids)
        wanted = participant_ids.map(&:to_s).sort
        combos_for(shift).detect do |combo|
          !combo.empty? && combo.participant_ids.sort == wanted
        end
      end
    end
  end
end
