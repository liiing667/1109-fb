# frozen_string_literal: true

require "securerandom"

module Dry
  module Transaction
    module Peripheral
      # Coordinates asynchronous peripheral callbacks around a Dry::Transaction
      # issuance round.
      #
      # The coordinator is deliberately synchronous and deterministic:
      # callback methods represent events arriving on successive ticks. It does
      # not start background threads or timers. Thread safety is provided by
      # the {Ledger} monitor for state transitions; the transaction itself is
      # invoked outside that lock.
      #
      # The core safety rules are:
      #
      # * A callback carrying an old generation is fenced out of a formal retry.
      # * Duplicate delivery of one callback id is idempotent.
      # * Different completion events for one active/current generation coalesce
      #   to one continuation execution.
      # * A canceled round never starts a new issuance continuation.
      # * Success is accepted only when a real confirmed receipt is available.
      # * Terminal round state is bounded and reclaimable.
      class Coordinator
        attr_reader :transaction
        attr_reader :continuation
        attr_reader :sequence_service
        attr_reader :receipt_store
        attr_reader :ledger
        attr_reader :clock
        attr_reader :retention_ttl
        attr_reader :id_generator
        attr_reader :raise_errors

        def initialize(
          transaction: nil,
          continuation: nil,
          sequence_service: nil,
          receipt_store: nil,
          ledger: nil,
          clock: Clock.new,
          retention_ttl: 3_600,
          max_terminal_rounds: 4_096,
          max_callback_entries: 20_000,
          id_generator: nil,
          raise_errors: false
        )
          @transaction = transaction
          @continuation = continuation
          @sequence_service = sequence_service
          @receipt_store = receipt_store
          @ledger = ledger || Ledger.new(
            clock: clock,
            retention_ttl: retention_ttl,
            max_terminal_rounds: max_terminal_rounds,
            max_callback_entries: max_callback_entries
          )
          @clock = @ledger.clock
          @retention_ttl = @ledger.retention_ttl
          @id_generator = id_generator || -> { SecureRandom.uuid }
          @raise_errors = raise_errors
        end

        # Opens a business round. The round id is the correlation key shared by
        # the application, callbacks, transaction attempts and external records.
        def open_round(application_id:, round_id: nil, input: {}, idempotency_key: nil, metadata: {})
          raise ArgumentError, "application_id is required" if application_id.nil?

          id = round_id || id_generator.call
          now = clock.now_monotonic

          ledger.synchronize do
            raise RoundAlreadyExistsError.new(id) if ledger.get(id)

            round = RoundState.new(
              id: id,
              application_id: application_id,
              input: Snapshot.call(input),
              idempotency_key: idempotency_key || "#{application_id}:#{id}",
              now: now,
              metadata: metadata
            )
            ledger.add_round(round)
            ledger.increment(:rounds_opened)
            round
          end
        end

        # Records an application cancellation request. The normal cleanup/
        # finalization callback is processed separately by {#finalize_callback}.
        def cancel_application(round_id, reason: nil)
          round = find_round!(round_id)
          now = clock.now_monotonic

          ledger.synchronize do
            round.cancel_requested = true
            round.cancel_reason = reason
            round.cancel_requested_at ||= now
            round.updated_at = now
            round.status = :cancel_requested unless round.terminal?
            ledger.increment(:cancel_requests)
          end

          round
        end

        # Routes a callback using the same vocabulary as the business flow.
        def receive_callback(kind_or_options = nil, **options)
          kind = options.delete(:kind) || kind_or_options

          case kind.to_sym
          when :finalize, :cleanup, :closing, :finalization
            finalize_callback(**options)
          when :continue, :resume, :continuation
            continue_callback(**options)
          when :retry
            retry_round(options.fetch(:round_id), **options.except(:kind))
          else
            raise ArgumentError, "Unknown peripheral callback kind: #{kind.inspect}"
          end
        end

        # Processes the closing/cleanup callback sent after cancellation or after
        # a peripheral stage has finished.
        def finalize_callback(round_id:, callback_id: nil, payload: {}, **_options)
          round = find_round!(round_id)
          now = clock.now_monotonic
          data = unwrap_result(payload)

          if callback_id && (record = ledger.callback_record(callback_id))
            ledger.increment(:duplicate_callbacks)
            return Outcome.new(record[:kind] || :duplicate, round: round, duplicate: true, details: record)
          end

          event = CallbackEvent.new(
            id: id_generator.call,
            kind: :finalize,
            generation: round.generation,
            callback_id: callback_id,
            payload: Snapshot.call(data),
            received_at: now
          )

          kind = :finalized
          receipt = nil

          ledger.synchronize do
            round.events << event
            round.remember_callback_id(callback_id)
            ledger.increment(:callback_events)
            ledger.increment(:finalize_callbacks)

            if round.status == :issued
              # Cancellation arrives after issuance is already confirmed. Keep
              # the real receipt and let reconciliation report the conflict.
              round.cancel_requested = true
              round.cleanup_confirmed_at = now
              round.updated_at = now
              kind = :cancel_after_issuance
              ledger.increment(:cancellation_after_issuance)
            elsif round.status == :canceled
              kind = :duplicate
            elsif round.cancel_requested && cleanup_failure?(data)
              round.cleanup_error = data[:error]
              round.status = :cancel_requested
              round.updated_at = now
              kind = :cleanup_failed
              ledger.increment(:cleanup_failures)
            elsif cancellation_payload?(data) || round.cancel_requested
              round.cancel_requested = true
              round.cleanup_confirmed_at = now
              round.status = :canceled
              round.terminal_at = now
              round.retain_until = now + retention_ttl

              receipt_source = if data.is_a?(Hash)
                                 data[:receipt] || data[:business_receipt] ||
                                   data[:sequence_receipt] || data
                               else
                                 data
                               end
              receipt = Receipt.normalize(
                receipt_source,
                round_id: round.id,
                attempt: round.generation,
                idempotency_key: round.idempotency_key,
                now: now
              )
              if receipt&.confirmed?
                round.receipts << receipt unless round.receipts.include?(receipt)
              end

              ledger.mark_terminal(round, now)
              ledger.increment(:rounds_canceled)
              kind = :canceled
            else
              round.cleanup_received_at = now
              round.updated_at = now
            end

            ledger.remember_callback(callback_id, kind: kind, round_id: round.id, received_at: now)
          end

          Outcome.new(kind, round: round, event: event, receipt: receipt)
        end

        # Processes the real continuation callback for the next peripheral stage.
        def continue_callback(round_id:, callback_id: nil, payload: {})
          round = find_round!(round_id)
          now = clock.now_monotonic
          data = unwrap_result(payload || {})
          requested_generation = generation_from_payload(data, round.generation)

          if callback_id && (record = ledger.callback_record(callback_id))
            ledger.increment(:duplicate_callbacks)
            return Outcome.new(
              record[:kind] || :duplicate,
              round: round,
              duplicate: true,
              receipt: round.confirmed_receipt,
              details: record
            )
          end

          event = CallbackEvent.new(
            id: id_generator.call,
            kind: :continue,
            generation: requested_generation,
            callback_id: callback_id,
            payload: Snapshot.call(data),
            received_at: now
          )

          claim = nil
          kind = nil
          reason = nil

          ledger.synchronize do
            round.events << event
            round.remember_callback_id(callback_id)
            ledger.increment(:callback_events)
            ledger.increment(:continue_callbacks)

            if requested_generation < round.generation
              event.stale = true
              kind = :stale
              reason = "callback generation #{requested_generation} is older than current #{round.generation}"
              ledger.increment(:stale_callbacks)
            elsif round.status == :canceled || round.cancel_requested
              event.stale = true
              kind = round.status == :canceled ? :canceled : :cancel_blocked
              reason = "round cancellation is in effect"
              ledger.increment(:canceled_callbacks)
            elsif round.status == :issued
              kind = :duplicate
              reason = "round already has a confirmed issuance"
              ledger.increment(:duplicate_completions)
            elsif round.status == :running
              kind = :in_progress
              reason = "current attempt is already running"
            elsif round.status == :failed
              kind = :retry_required
              reason = "previous attempt failed; call #retry! for a formal rerun"
            elsif %i[dead reconciliation_required].include?(round.status)
              kind = :blocked
              reason = "round is in terminal or reconciliation-required state"
            else
              token = id_generator.call
              key = idempotency_key_for(round, round.generation)
              attempt = Attempt.new(
                generation: round.generation,
                idempotency_key: key,
                token: token,
                status: :running,
                started_at: now
              )
              round.attempts << attempt
              round.status = :running
              round.active_token = token
              round.updated_at = now
              claim = { token: token, attempt: attempt, key: key }
              kind = :running
              ledger.remember_callback(
                callback_id,
                kind: :in_progress,
                round_id: round.id,
                started_at: now
              )
            end
          end

          return Outcome.new(
            kind,
            round: round,
            event: event,
            receipt: round.confirmed_receipt,
            reason: reason
          ) unless claim

          execute_continuation(round, event, claim)
        end

        # Starts a formal safe retry after a genuine failure.
        #
        # The generation is incremented before execution, so late callbacks from
        # the failed attempt are fenced as stale. A new idempotency key is used
        # for the new attempt unless the round has an explicit key scheme.
        def retry_round(round_id, input: nil, reason: nil, callback_id: nil)
          round = find_round!(round_id)
          new_generation = nil
          retry_callback_id = callback_id ||
            "retry:#{round.id}:#{round.generation + 1}:#{id_generator.call}"

          ledger.synchronize do
            raise RetryNotAllowedError.new(round.id, round.status) unless round.retryable?

            round.generation += 1
            new_generation = round.generation
            round.input = Snapshot.call(input) if input
            round.status = :queued
            round.active_token = nil
            round.last_error = nil
            round.last_kind = nil

            retry_event = CallbackEvent.new(
              id: id_generator.call,
              kind: :retry,
              generation: new_generation,
              callback_id: retry_callback_id,
              payload: { reason: reason },
              received_at: clock.now_monotonic
            )
            round.events << retry_event
            round.remember_callback_id(retry_callback_id)
            ledger.increment(:retries)
          end

          continue_callback(
            round_id,
            callback_id: retry_callback_id,
            payload: { generation: new_generation, retry: true, reason: reason }
          )
        end
        alias retry! retry_round

        # Compares local state with external sequence requests/receipts. It does
        # not execute the transaction or allocate a sequence number.
        def reconcile(round_id)
          round = find_round!(round_id)
          requests = external_requests(round)
          receipts = external_receipts(round, requests)
          discrepancies = []

          round.events.each do |event|
            next unless event.kind == :continue && event.generation < round.generation

            discrepancies << {
              code: :stale_callback,
              event_id: event.id,
              callback_id: event.callback_id,
              event_generation: event.generation,
              current_generation: round.generation
            }
          end

          requests
            .group_by { |request| attribute(request, :idempotency_key) || attribute(request, :key) }
            .each do |key, group|
              next if key.nil? || group.size <= 1

              sequence_numbers = group.filter_map do |request|
                attribute(request, :sequence_number) ||
                  attribute(attribute(request, :result), :sequence_number)
              end.compact.uniq

              if sequence_numbers.size > 1
                discrepancies << {
                  code: :duplicate_requests_with_distinct_sequences,
                  idempotency_key: key,
                  request_count: group.size,
                  sequence_numbers: sequence_numbers
                }
              end
              # Same key/sequence is the explicitly repeatable idempotent
              # pattern and remains reconcilable rather than being treated as a
              # second issuance.
            end

          sequence_numbers = receipts.map { |receipt| attribute(receipt, :sequence_number) }.compact.uniq
          if sequence_numbers.size > 1
            discrepancies << {
              code: :multiple_confirmed_sequence_numbers,
              sequence_numbers: sequence_numbers
            }
          end

          if round.status == :issued
            discrepancies << { code: :local_issued_without_confirmed_receipt } unless round.confirmed_receipt
            discrepancies << { code: :missing_external_sequence_request } if requests.empty?
          end

          if round.cancel_requested? && round.status == :issued
            discrepancies << { code: :cancellation_after_issuance, status: round.status }
          end

          adopted = round.confirmed_receipt ||
                    receipts.find do |receipt|
                      receipt.is_a?(Receipt) ? receipt.confirmed? :
                        !attribute(receipt, :sequence_number).nil?
                    end

          ReconciliationReport.new(
            round: round,
            external_requests: requests,
            external_receipts: receipts,
            discrepancies: discrepancies,
            adopted_receipt: adopted,
            generated_at: clock.now_monotonic
          )
        end

        def round_snapshot(round_id)
          find_round!(round_id).to_h
        end

        def stats
          rounds = ledger.all_rounds
          status_counts = rounds.each_with_object(Hash.new(0)) { |round, counts| counts[round.status] += 1 }

          ledger.counters.merge(
            rounds_stored: rounds.size,
            terminal_rounds: ledger.terminal_rounds_size,
            status_counts: status_counts
          )
        end

        def reap!(now = clock.now_monotonic)
          ledger.reap!(now)
        end

        private

        def find_round!(round_id)
          ledger.synchronize { ledger.get(round_id) } or raise RoundNotFoundError.new(round_id)
        end

        def execute_continuation(round, event, claim)
          attempt = claim[:attempt]
          key = claim[:key]
          context = build_context(round, event, round.generation, key)
          started_at = clock.now_monotonic
          result = nil
          error = nil
          kind = :succeeded
          receipt = nil

          begin
            result = invoke_continuation(context)
          rescue StandardError => e
            error = e
            kind = :exception
          ensure
            finished_at = clock.now_monotonic
          end

          duration = finished_at - started_at

          if error.nil?
            kind, receipt, error = interpret_result(result, round, key, finished_at)
          end

          ledger.synchronize do
            attempt.status = kind == :succeeded ? :succeeded : kind
            attempt.finished_at = finished_at
            attempt.duration = duration
            attempt.error = error
            attempt.receipt = receipt
            round.active_token = nil
            round.updated_at = finished_at
            round.last_error = error
            round.last_kind = kind

            if kind == :succeeded
              round.receipts << receipt unless round.receipts.include?(receipt)
              round.status = :issued
              round.terminal_at = finished_at
              round.retain_until = finished_at + retention_ttl
              ledger.mark_terminal(round, finished_at)
              ledger.increment(:successful_continuations)
            else
              round.status = :failed
              ledger.increment(:"#{kind}_attempts")
            end

            ledger.remember_callback(
              event.callback_id,
              kind: kind,
              round_id: round.id,
              receipt: receipt&.to_h,
              finished_at: finished_at
            )
          end

          raise error if kind == :exception && raise_errors && error

          Outcome.new(kind, round: round, result: result, receipt: receipt, error: error, event: event)
        end

        def interpret_result(result, round, key, now)
          if result.respond_to?(:success?)
            if result.success?
              receipt = Receipt.normalize(
                result.value!,
                round_id: round.id,
                attempt: round.generation,
                idempotency_key: key,
                now: now
              )
              if receipt&.confirmed?
                [:succeeded, receipt, nil]
              else
                error = UnconfirmedActionError.new(
                  round.id,
                  round.generation,
                  "result had no sequence/receipt evidence"
                )
                [:unconfirmed, nil, error]
              end
            else
              failure = result.respond_to?(:failure) ? result.failure : result
              [:failed, nil, failure]
            end
          else
            receipt = Receipt.normalize(
              result,
              round_id: round.id,
              attempt: round.generation,
              idempotency_key: key,
              now: now
            )
            if receipt&.confirmed?
              [:succeeded, receipt, nil]
            else
              error = UnconfirmedActionError.new(
                round.id,
                round.generation,
                "callable returned no confirmed receipt"
              )
              [:unconfirmed, nil, error]
            end
          end
        end

        def invoke_continuation(context)
          if transaction
            transaction.call(context)
          elsif continuation
            continuation.call(context)
          elsif sequence_service
            sequence_service.issue(
              round_id: context[:round_id],
              attempt_id: context[:attempt_id],
              idempotency_key: context[:idempotency_key],
              application_id: context[:application_id],
              payload: context[:callback_payload]
            )
          else
            raise Error, "Coordinator requires a transaction:, continuation:, or sequence_service:"
          end
        end

        def build_context(round, event, generation, key)
          input = Snapshot.call(round.input)
          context = input.is_a?(Hash) ? input.dup : { input: input }

          context.merge!(
            round_id: round.id,
            application_id: round.application_id,
            generation: generation,
            attempt_id: generation,
            idempotency_key: key,
            callback_id: event&.callback_id,
            callback_kind: event&.kind,
            callback_payload: Snapshot.call(event&.payload),
            cancel_requested: round.cancel_requested?,
            coordinator: self
          )
          context
        end

        def idempotency_key_for(round, generation)
          base = round.idempotency_key || round.id
          "#{base}:attempt-#{generation}"
        end

        def generation_from_payload(data, default)
          return default unless data.is_a?(Hash)

          raw = data[:generation] || data[:generation_number] || data[:attempt]
          return default if raw.nil?

          Integer(raw)
        rescue ArgumentError, TypeError
          default
        end

        def cancellation_payload?(data)
          return false unless data.is_a?(Hash)

          return true if data[:cancelled] == true || data[:canceled] == true
          return true if data[:cancelled].to_s.downcase == "true" || data[:canceled].to_s.downcase == "true"

          %i[canceled cancelled].include?(data[:status]&.to_sym) ||
            data[:outcome].to_s.downcase == "canceled" ||
            data[:outcome].to_s.downcase == "cancelled"
        end

        def cleanup_failure?(data)
          return false unless data.is_a?(Hash)

          status = data[:status].to_s.downcase
          return true if %w[failed error timeout rejected].include?(status)

          data.key?(:error) && !data[:error].nil?
        end

        def unwrap_result(payload)
          if payload.respond_to?(:success?) && payload.respond_to?(:value!)
            if payload.success?
              payload.value!
            else
              failure = payload.respond_to?(:failure) ? payload.failure : payload
              { error: failure, status: :failed }
            end
          else
            payload
          end
        end

        def external_requests(round)
          return [] unless sequence_service

          if sequence_service.respond_to?(:requests_for_round)
            Array(sequence_service.requests_for_round(round.id))
          elsif sequence_service.respond_to?(:requests)
            Array(sequence_service.requests).select { |request| attribute(request, :round_id) == round.id }
          else
            []
          end
        end

        def external_receipts(round, requests)
          if sequence_service.respond_to?(:receipts_for_round)
            Array(sequence_service.receipts_for_round(round.id))
          elsif sequence_service.respond_to?(:receipts)
            Array(sequence_service.receipts).select { |receipt| attribute(receipt, :round_id) == round.id }
          else
            requests.filter_map do |request|
              value = attribute(request, :result)
              value.is_a?(Receipt) ? value : Receipt.normalize(value, round_id: round.id, attempt: round.generation)
            end
          end
        end

        def attribute(object, name)
          return object[name] if object.is_a?(Hash)
          return object.public_send(name) if object.respond_to?(name)

          nil
        end
      end
    end
  end
end
