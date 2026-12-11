# frozen_string_literal: true

module Dry
  module Transaction
    module Peripheral
      # A real business/external receipt for one confirmed issuance action.
      #
      # The coordinator accepts a receipt only when it carries both the external
      # sequence number and a stable receipt/issuance identifier. Callback
      # payloads and local success values are normalized through
      # {.normalize}, but missing evidence remains unconfirmed.
      class Receipt
        attr_reader :round_id
        attr_reader :attempt
        attr_reader :sequence_number
        attr_reader :receipt_number
        attr_reader :idempotency_key
        attr_reader :source
        attr_reader :status
        attr_reader :raw
        attr_reader :confirmed_at

        def initialize(round_id:, attempt:, sequence_number: nil, receipt_number: nil,
                       idempotency_key: nil, source: :unknown, status: :issued,
                       raw: nil, confirmed_at: nil)
          @round_id = round_id
          @attempt = attempt
          @sequence_number = sequence_number
          @receipt_number = receipt_number
          @idempotency_key = idempotency_key
          @source = source.to_sym
          @status = status.to_sym
          @raw = raw
          @confirmed_at = confirmed_at
        end

        def confirmed?
          status == :issued &&
            !sequence_number.nil? &&
            !receipt_number.nil?
        end

        def to_h
          {
            round_id: round_id,
            attempt: attempt,
            sequence_number: sequence_number,
            receipt_number: receipt_number,
            idempotency_key: idempotency_key,
            source: source,
            status: status,
            confirmed: confirmed?,
            confirmed_at: confirmed_at,
            raw: raw
          }
        end

        def ==(other)
          other.is_a?(Receipt) &&
            round_id == other.round_id &&
            attempt == other.attempt &&
            sequence_number == other.sequence_number &&
            receipt_number == other.receipt_number &&
            idempotency_key == other.idempotency_key
        end
        alias eql? ==

        def hash
          [round_id, attempt, sequence_number, receipt_number, idempotency_key].hash
        end

        # Normalizes a Dry result, hash, or receipt-like object.
        #
        # Returns +nil+ when the value cannot be interpreted as a receipt.
        def self.normalize(value, round_id:, attempt:, idempotency_key: nil, now: nil)
          return value if value.is_a?(Receipt)

          if value.respond_to?(:success?) && value.respond_to?(:value!)
            return nil unless value.success?

            value = value.value!
          end

          if value.is_a?(Hash)
            data = value.each_with_object({}) { |(key, item), hash| hash[key.to_sym] = item }

            nested = data[:receipt] || data[:business_receipt] || data[:sequence_receipt]
            if nested && !nested.is_a?(Receipt) && !nested.is_a?(Hash)
              return normalize(
                nested,
                round_id: round_id,
                attempt: attempt,
                idempotency_key: data[:idempotency_key] || idempotency_key,
                now: now
              )
            end

            if nested.is_a?(Hash) || nested.is_a?(Receipt)
              return normalize(
                nested,
                round_id: data[:round_id] || round_id,
                attempt: data[:attempt] || data[:attempt_id] || attempt,
                idempotency_key: data[:idempotency_key] || idempotency_key,
                now: now
              )
            end

            sequence_number = data[:sequence_number] || data[:sequence_no] ||
                             data[:external_sequence] || data[:seq] || data[:number]
            receipt_number = data[:receipt_number] || data[:receipt_no] ||
                             data[:business_receipt_no] || data[:issuance_id] ||
                             data[:document_number] || data[:id]
            status = data[:status]
            status = :issued if status.nil? && data[:confirmed] != false
            status = :pending if status.nil? && data[:confirmed] == false

            return new(
              round_id: data[:round_id] || round_id,
              attempt: data[:attempt] || data[:attempt_id] || attempt,
              sequence_number: sequence_number,
              receipt_number: receipt_number,
              idempotency_key: data[:idempotency_key] || idempotency_key,
              source: data[:source] || data[:receipt_source] || :transaction,
              status: status || :pending,
              raw: data[:raw] || value,
              confirmed_at: data[:confirmed_at] || now
            )
          end

          if value.respond_to?(:sequence_number) && value.respond_to?(:receipt_number)
            return new(
              round_id: value.respond_to?(:round_id) ? value.round_id : round_id,
              attempt: value.respond_to?(:attempt) ? value.attempt : attempt,
              sequence_number: value.sequence_number,
              receipt_number: value.receipt_number,
              idempotency_key: value.respond_to?(:idempotency_key) ? value.idempotency_key : idempotency_key,
              source: value.respond_to?(:source) ? value.source : :object,
              status: value.respond_to?(:status) ? value.status : :issued,
              raw: value,
              confirmed_at: now
            )
          end

          nil
        end
      end
    end
  end
end
