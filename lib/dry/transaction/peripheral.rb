# frozen_string_literal: true

require_relative "peripheral/errors"
require_relative "peripheral/clock"
require_relative "peripheral/snapshot"
require_relative "peripheral/receipt"
require_relative "peripheral/ledger"
require_relative "peripheral/outcome"
require_relative "peripheral/reconciliation_report"
require_relative "peripheral/coordinator"
require_relative "peripheral/in_memory_sequence_service"

module Dry
  module Transaction
    # Peripheral stage coordination for asynchronous callbacks, completion
    # reconciliation, cancellation fencing and safe retries.
    #
    # This namespace is intentionally opt-in: existing Dry::Transaction flows
    # continue to work unchanged. A typical issuance flow opens a round, lets a
    # transaction perform the confirmed external action, and feeds cleanup and
    # continuation callbacks back through {Peripheral::Coordinator}.
    #
    #   coordinator = Dry::Transaction::Peripheral::Coordinator.new(
    #     transaction: IssuanceTransaction.new
    #   )
    #   round = coordinator.open_round(
    #     application_id: application.id,
    #     round_id: application.issuance_round_id,
    #     input: { application: application }
    #   )
    #   coordinator.continue_callback(round.id, callback_id: continuation.id)
    #
    #   coordinator.cancel_application(round.id)
    #   coordinator.finalize_callback(round.id, callback_id: cleanup.id)
    #
    # A failed attempt is retried with a new generation:
    #
    #   coordinator.retry!(round.id)
    module Peripheral
      VERSION = "0.1.0"
    end
  end
end
