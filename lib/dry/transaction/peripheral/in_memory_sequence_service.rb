# frozen_string_literal: true

require "dry/monads"

module Dry
  module Transaction
    module Peripheral
      # Deterministic in-memory external sequence service used by examples and
      # specs.
      #
      # It records every received request separately from allocated sequence
      # numbers. With the default idempotent behavior, repeated requests using
      # the same key return the same receipt and do not consume another number.
      class InMemorySequenceService
        include Dry::Monads[:result]

        Request = Struct.new(
          :id, :round_id, :attempt_id, :idempotency_key, :application_id,
          :received_at, :result, :duplicate, keyword_init: true
        )

        attr_reader :requests, :receipts_by_round

        def initialize(start: 1, clock: Clock.new, idempotent: true, fail_next: 0)
          @clock = clock
          @idempotent = idempotent
          @next_number = start
          @failures_remaining = fail_next.to_i
          @mutex = Mutex.new
          @requests = []
          @receipts_by_key = {}
          @receipts_by_round = Hash.new { |hash, key| hash[key] = [] }
          @request_id = 0
        end

        def issue(round_id:, attempt_id:, idempotency_key:, application_id: nil, payload: nil, **_options)
          @mutex.synchronize do
            now = @clock.now_monotonic
            @request_id += 1

            if @failures_remaining.positive?
              @failures_remaining -= 1
              request = Request.new(
                id: @request_id,
                round_id: round_id,
                attempt_id: attempt_id,
                idempotency_key: idempotency_key,
                application_id: application_id,
                received_at: now,
                result: Failure("sequence service unavailable"),
                duplicate: false
              )
              @requests << request
              return Failure("sequence service unavailable")
            end

            if @idempotent && @receipts_by_key.key?(idempotency_key)
              receipt = @receipts_by_key[idempotency_key]
              @requests << Request.new(
                id: @request_id,
                round_id: round_id,
                attempt_id: attempt_id,
                idempotency_key: idempotency_key,
                application_id: application_id,
                received_at: now,
                result: receipt,
                duplicate: true
              )
              return receipt
            end

            sequence_number = @next_number
            @next_number += 1
            receipt = Receipt.new(
              round_id: round_id,
              attempt: attempt_id,
              sequence_number: sequence_number,
              receipt_number: "SEQ-#{format("%06d", sequence_number)}",
              idempotency_key: idempotency_key,
              source: :in_memory_sequence_service,
              status: :issued,
              raw: { application_id: application_id, payload: payload },
              confirmed_at: now
            )

            @receipts_by_key[idempotency_key] = receipt
            @receipts_by_round[round_id] << receipt
            @requests << Request.new(
              id: @request_id,
              round_id: round_id,
              attempt_id: attempt_id,
              idempotency_key: idempotency_key,
              application_id: application_id,
              received_at: now,
              result: receipt,
              duplicate: false
            )
            receipt
          end
        end

        def fail_next!
          @mutex.synchronize { @failures_remaining += 1 }
        end

        def requests_for_round(round_id)
          @mutex.synchronize { @requests.select { |request| request.round_id == round_id }.dup }
        end

        def receipts_for_round(round_id)
          @mutex.synchronize { @receipts_by_round[round_id].dup }
        end
      end
    end
  end
end
