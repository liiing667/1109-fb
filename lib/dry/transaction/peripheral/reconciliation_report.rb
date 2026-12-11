# frozen_string_literal: true

module Dry
  module Transaction
    module Peripheral
      # Comparison of local round state with real external sequence requests
      # and receipts.
      class ReconciliationReport
        attr_reader :round
        attr_reader :external_requests
        attr_reader :external_receipts
        attr_reader :discrepancies
        attr_reader :adopted_receipt
        attr_reader :generated_at

        def initialize(round:, external_requests: [], external_receipts: [],
                       discrepancies: [], adopted_receipt: nil, generated_at: nil)
          @round = round
          @external_requests = external_requests.dup.freeze
          @external_receipts = external_receipts.dup.freeze
          @discrepancies = discrepancies.dup.freeze
          @adopted_receipt = adopted_receipt
          @generated_at = generated_at
        end

        def consistent?
          discrepancies.empty?
        end

        def duplicate_request_groups
          external_requests
            .group_by { |request| attribute(request, :idempotency_key) || attribute(request, :key) }
            .select { |_key, requests| requests.size > 1 }
            .values
        end

        def sequence_numbers
          external_receipts
            .map { |receipt| attribute(receipt, :sequence_number) }
            .compact
            .uniq
        end

        def to_h
          {
            round_id: round.id,
            status: round.status,
            generation: round.generation,
            consistent: consistent?,
            discrepancies: discrepancies,
            external_request_count: external_requests.size,
            external_receipt_count: external_receipts.size,
            sequence_numbers: sequence_numbers,
            duplicate_request_groups: duplicate_request_groups.map { |group| group.size },
            adopted_receipt: adopted_receipt&.to_h,
            generated_at: generated_at
          }
        end

        private

        def attribute(object, name)
          return object[name] if object.is_a?(Hash)
          return object.public_send(name) if object.respond_to?(name)

          nil
        end
      end
    end
  end
end
