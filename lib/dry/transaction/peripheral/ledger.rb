# frozen_string_literal: true

require "monitor"

module Dry
  module Transaction
    module Peripheral
      # One callback/continuation event observed for a round.
      CallbackEvent = Struct.new(
        :id, :kind, :generation, :callback_id, :payload,
        :received_at, :duplicate, :stale, keyword_init: true
      )

      # One formal execution attempt for a round generation.
      Attempt = Struct.new(
        :generation, :idempotency_key, :token, :status,
        :started_at, :finished_at, :duration, :error, :receipt,
        keyword_init: true
      )

      # Mutable state for one business issuance round.
      #
      # Instances are only mutated while holding the {Ledger} monitor. The
      # slow Dry::Transaction call is performed outside that lock.
      class RoundState
        TERMINAL_STATUSES = %i[issued canceled dead].freeze

        attr_reader :id
        attr_reader :application_id
        attr_reader :events
        attr_reader :attempts
        attr_reader :receipts
        attr_reader :callback_ids

        attr_accessor :input
        attr_accessor :idempotency_key
        attr_accessor :generation
        attr_accessor :status
        attr_accessor :cancel_requested
        attr_accessor :cancel_reason
        attr_accessor :cancel_requested_at
        attr_accessor :cleanup_confirmed_at
        attr_accessor :cleanup_received_at
        attr_accessor :cleanup_error
        attr_accessor :created_at
        attr_accessor :updated_at
        attr_accessor :terminal_at
        attr_accessor :retain_until
        attr_accessor :active_token
        attr_accessor :last_error
        attr_accessor :last_kind
        attr_accessor :metadata

        def initialize(id:, application_id:, input:, idempotency_key:, now:, metadata: {})
          @id = id
          @application_id = application_id
          @input = input
          @idempotency_key = idempotency_key
          @generation = 1
          @status = :open
          @cancel_requested = false
          @cancel_reason = nil
          @cancel_requested_at = nil
          @cleanup_confirmed_at = nil
          @cleanup_received_at = nil
          @cleanup_error = nil
          @created_at = now
          @updated_at = now
          @terminal_at = nil
          @retain_until = nil
          @active_token = nil
          @last_error = nil
          @last_kind = nil
          @metadata = metadata.dup
          @events = []
          @attempts = []
          @receipts = []
          @callback_ids = []
        end

        def terminal?
          TERMINAL_STATUSES.include?(status)
        end

        def retryable?
          status == :failed
        end

        def callback_seen?(callback_id)
          !callback_id.nil? && callback_ids.include?(callback_id)
        end

        def remember_callback_id(callback_id)
          return if callback_id.nil? || callback_seen?(callback_id)

          callback_ids << callback_id
        end

        def current_attempt
          attempts.last
        end

        def confirmed_receipt
          receipts.reverse.find(&:confirmed?)
        end

        def to_h
          {
            id: id,
            application_id: application_id,
            input: input,
            idempotency_key: idempotency_key,
            generation: generation,
            status: status,
            cancel_requested: cancel_requested,
            cancel_reason: cancel_reason,
            cancel_requested_at: cancel_requested_at,
            cleanup_confirmed_at: cleanup_confirmed_at,
            cleanup_received_at: cleanup_received_at,
            cleanup_error: cleanup_error.respond_to?(:message) ? cleanup_error.message : cleanup_error,
            created_at: created_at,
            updated_at: updated_at,
            terminal_at: terminal_at,
            retain_until: retain_until,
            last_kind: last_kind,
            last_error: last_error.respond_to?(:message) ? last_error.message : last_error,
            callback_ids: callback_ids.dup,
            events: events.map { |event| event.to_h },
            attempts: attempts.map { |attempt| attempt.to_h },
            receipts: receipts.map(&:to_h),
            metadata: metadata
          }
        end
      end

      # Thread-safe in-memory ledger with bounded terminal history.
      #
      # The default retention and LRU cap ensure that many finished/canceled
      # approval rounds do not leave unbounded state in a long-lived process.
      class Ledger
        attr_reader :clock
        attr_reader :retention_ttl
        attr_reader :max_terminal_rounds
        attr_reader :max_callback_entries

        def initialize(clock: Clock.new, retention_ttl: 3_600,
                       max_terminal_rounds: 4_096, max_callback_entries: 20_000)
          @clock = clock
          @retention_ttl = retention_ttl
          @max_terminal_rounds = max_terminal_rounds
          @max_callback_entries = max_callback_entries
          @monitor = Monitor.new
          @rounds = {}
          @application_ids = {}
          @callbacks = {}
          @terminal_ids = []
          @counters = Hash.new(0)
        end

        def synchronize(&block)
          @monitor.synchronize(&block)
        end

        def add_round(round)
          @rounds[round.id] = round
          @application_ids[round.application_id] = round.id if round.application_id
        end

        def get(round_id)
          @rounds[round_id]
        end

        def get_by_application(application_id)
          @rounds[@application_ids[application_id]]
        end

        def all_rounds
          @rounds.values
        end

        def callback_record(callback_id)
          @callbacks[callback_id]
        end

        def remember_callback(callback_id, record = nil, **attributes)
          return unless callback_id

          @callbacks[callback_id] = record || attributes
          @callbacks.shift while @callbacks.size > max_callback_entries
        end

        def increment(name, amount = 1)
          @counters[name] += amount
        end

        def counters
          @counters.dup
        end

        def rounds_size
          @rounds.size
        end

        def terminal_rounds_size
          @terminal_ids.size
        end

        def mark_terminal(round, now)
          @terminal_ids << round.id unless @terminal_ids.include?(round.id)
          round.terminal_at ||= now
          round.retain_until ||= now + retention_ttl

          # Cap eviction is O(1) amortized on the hot success path. Expired
          # rounds are removed by {#reap!}, typically driven by a scheduler or
          # after a batch of invalidated approvals.
          if max_terminal_rounds
            while @terminal_ids.size > max_terminal_rounds
              remove_round_locked(@terminal_ids.shift)
            end
          end
        end

        # Removes expired terminal rounds and applies the terminal LRU cap.
        def reap!(now = clock.now_monotonic)
          @monitor.synchronize { reap_terminal_locked(now) }
        end

        private

        def reap_terminal_locked(now)
          removed = 0

          @terminal_ids.dup.each do |round_id|
            round = @rounds[round_id]
            next unless round&.retain_until && round.retain_until <= now

            remove_round_locked(round_id)
            removed += 1
          end

          if max_terminal_rounds
            while @terminal_ids.size > max_terminal_rounds
              remove_round_locked(@terminal_ids.shift)
              removed += 1
            end
          end

          removed
        end

        def remove_round_locked(round_id)
          round = @rounds.delete(round_id)

          if round && @application_ids[round.application_id] == round_id
            @application_ids.delete(round.application_id)
          end

          @terminal_ids.delete(round_id)
        end
      end
    end
  end
end
