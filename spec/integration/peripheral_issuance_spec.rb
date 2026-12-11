# frozen_string_literal: true

require "dry-transaction"

class PeripheralSpecCallLog
  def initialize
    @entries = []
    @mutex = Mutex.new
  end

  def record(entry)
    @mutex.synchronize { @entries << entry }
    entry
  end

  def entries
    @mutex.synchronize { @entries.dup }
  end

  def step_names_for(round_id)
    entries.select { |entry| entry[:round_id] == round_id }.map { |entry| entry[:step] }
  end

  def count_for(round_id, step)
    entries.count { |entry| entry[:round_id] == round_id && entry[:step] == step }
  end
end

class PeripheralSpecBusinessStore
  attr_reader :records

  def initialize
    @records = []
    @mutex = Mutex.new
  end

  def record(receipt)
    @mutex.synchronize { @records << receipt }
    receipt
  end

  def for_round(round_id)
    records.select { |receipt| receipt.round_id == round_id }
  end
end

class PeripheralSpecSequence
  Request = Struct.new(
    :round_id, :attempt_id, :idempotency_key, :result, :duplicate,
    keyword_init: true
  )

  def initialize(clock: nil, idempotent: true)
    @clock = clock || Dry::Transaction::Peripheral::Clock.new
    @idempotent = idempotent
    @mutex = Mutex.new
    @requests = []
    @receipts = []
    @script = []
    @next_sequence = 1
  end

  def script(result)
    @script << result
  end

  def issue(round_id:, attempt_id:, idempotency_key:, application_id: nil, payload: nil, **_options)
    @mutex.synchronize do
      request = Request.new(
        round_id: round_id,
        attempt_id: attempt_id,
        idempotency_key: idempotency_key,
        duplicate: false
      )
      @requests << request

      scripted = @script.shift
      raise scripted if scripted.is_a?(Exception)

      if scripted
        request.result = scripted
        return scripted
      end

      if @idempotent
        existing = @receipts.find { |receipt| receipt.idempotency_key == idempotency_key }
        if existing
          request.result = existing
          request.duplicate = true
          return existing
        end
      end

      receipt = Dry::Transaction::Peripheral::Receipt.new(
        round_id: round_id,
        attempt: attempt_id,
        sequence_number: @next_sequence,
        receipt_number: format("SPEC-SEQ-%06d", @next_sequence),
        idempotency_key: idempotency_key,
        source: :spec_sequence_service,
        status: :issued,
        raw: { application_id: application_id, payload: payload },
        confirmed_at: @clock.now_monotonic
      )
      @next_sequence += 1
      @receipts << receipt
      request.result = receipt
      receipt
    end
  end

  def requests_for_round(round_id)
    @mutex.synchronize { @requests.select { |request| request.round_id == round_id }.dup }
  end

  def receipts_for_round(round_id)
    @mutex.synchronize { @receipts.select { |receipt| receipt.round_id == round_id }.dup }
  end

  def request_count(round_id)
    requests_for_round(round_id).size
  end
end

RSpec.describe Dry::Transaction::Peripheral::Coordinator do
  include Dry::Monads[:result]

  let(:clock) { Dry::Transaction::Peripheral::ManualClock.new }
  let(:sequence) { PeripheralSpecSequence.new(clock: clock) }
  let(:business_store) { PeripheralSpecBusinessStore.new }
  let(:call_log) { PeripheralSpecCallLog.new }

  def issuance_transaction
    Class.new do
      include Dry::Transaction

      step :allocate_sequence
      step :record_business_receipt

      def allocate_sequence(input)
        input[:call_log].record(
          step: :allocate_sequence,
          round_id: input[:round_id],
          attempt: input[:attempt_id]
        )

        response = input[:sequence_service].issue(
          round_id: input[:round_id],
          attempt_id: input[:attempt_id],
          idempotency_key: input[:idempotency_key],
          application_id: input[:application_id],
          payload: input[:callback_payload]
        )

        if response.is_a?(Dry::Monads::Result)
          response.fmap { |ticket| input.merge(sequence_ticket: ticket) }
        else
          Success(input.merge(sequence_ticket: response))
        end
      end

      def record_business_receipt(input)
        input[:call_log].record(
          step: :record_business_receipt,
          round_id: input[:round_id],
          attempt: input[:attempt_id]
        )

        ticket = input[:sequence_ticket]
        receipt = Dry::Transaction::Peripheral::Receipt.new(
          round_id: input[:round_id],
          attempt: input[:attempt_id],
          sequence_number: ticket.sequence_number,
          receipt_number: ticket.receipt_number,
          idempotency_key: input[:idempotency_key],
          source: :business_issuance,
          status: :issued,
          raw: ticket,
          confirmed_at: Process.clock_gettime(Process::CLOCK_MONOTONIC)
        )
        input[:business_store].record(receipt)
        Success(input.merge(business_receipt: receipt, receipt: receipt))
      end
    end.new
  end

  def coordinator(transaction: issuance_transaction, sequence_service: sequence, **options)
    described_class.new(
      transaction: transaction,
      sequence_service: sequence_service,
      clock: clock,
      retention_ttl: 60,
      max_terminal_rounds: 100,
      **options
    )
  end

  def open_round(coordinator, id, application: "APP-#{id}", extra_input: {})
    coordinator.open_round(
      application_id: application,
      round_id: id,
      input: {
        application_no: application,
        sequence_service: sequence,
        business_store: business_store,
        call_log: call_log
      }.merge(extra_input)
    )
  end

  describe "confirmed successful continuation" do
    it "runs the Dry Transaction once and adopts its real receipt" do
      coord = coordinator
      round = open_round(coord, "ROUND-OK")

      outcome = coord.continue_callback(round.id, callback_id: "continue-1", payload: { tick: 1 })

      expect(outcome).to be_succeeded
      expect(outcome.receipt.sequence_number).to eq(1)
      expect(outcome.receipt.receipt_number).to eq("SPEC-SEQ-000001")
      expect(round.status).to eq(:issued)
      expect(round.confirmed_receipt.source).to eq(:business_issuance)
      expect(sequence.request_count("ROUND-OK")).to eq(1)
      expect(business_store.for_round("ROUND-OK").size).to eq(1)
      expect(call_log.step_names_for("ROUND-OK")).to eq(
        %i[allocate_sequence record_business_receipt]
      )
    end

    it "coalesces distinct completion events and redelivered callback ids" do
      coord = coordinator
      round = open_round(coord, "ROUND-DUP")

      first = coord.continue_callback(round.id, callback_id: "continue-1")
      second_completion = coord.continue_callback(
        round.id,
        callback_id: "continue-from-peripheral-stage",
        payload: { source: :peripheral }
      )
      redelivery = coord.continue_callback(round.id, callback_id: "continue-1")

      expect(first).to be_succeeded
      expect(second_completion).to be_duplicate
      expect(redelivery).to be_duplicate
      expect(sequence.request_count("ROUND-DUP")).to eq(1)
      expect(business_store.for_round("ROUND-DUP").size).to eq(1)
      expect(call_log.count_for("ROUND-DUP", :allocate_sequence)).to eq(1)
      expect(call_log.count_for("ROUND-DUP", :record_business_receipt)).to eq(1)
      expect(coord.stats[:duplicate_completions]).to eq(1)
      expect(coord.stats[:duplicate_callbacks]).to eq(1)
    end
  end

  describe "cancellation and the following late continuation" do
    it "does not issue after the cleanup callback confirms cancellation" do
      coord = coordinator
      round = open_round(coord, "ROUND-CANCEL")

      coord.cancel_application(round.id, reason: "user withdrew application")
      clock.advance(1)
      cleanup = coord.finalize_callback(
        round.id,
        callback_id: "cleanup-1",
        payload: { status: "cleaned", callbacks_closed: true }
      )
      clock.advance(1)
      late_continue = coord.continue_callback(
        round.id,
        callback_id: "continue-next-tick",
        payload: { generation: 1, arrived_on_next_tick: true }
      )

      expect(cleanup.kind).to eq(:canceled)
      expect(late_continue.kind).to eq(:canceled)
      expect(round.status).to eq(:canceled)
      expect(round.cleanup_confirmed_at).not_to be_nil
      expect(sequence.request_count("ROUND-CANCEL")).to eq(0)
      expect(call_log.step_names_for("ROUND-CANCEL")).to be_empty
    end

    it "blocks a continuation that arrives before cleanup confirmation" do
      coord = coordinator
      round = open_round(coord, "ROUND-CANCEL-RACE")

      coord.cancel_application(round.id)
      early_continue = coord.continue_callback(round.id, callback_id: "continue-early")
      cleanup = coord.finalize_callback(round.id, callback_id: "cleanup-race")
      duplicate_cleanup = coord.finalize_callback(round.id, callback_id: "cleanup-race")
      other_cleanup_event = coord.finalize_callback(round.id, callback_id: "cleanup-2")

      expect(early_continue.kind).to eq(:cancel_blocked)
      expect(cleanup.kind).to eq(:canceled)
      expect(duplicate_cleanup).to be_duplicate
      expect(other_cleanup_event.kind).to eq(:duplicate)
      expect(sequence.request_count("ROUND-CANCEL-RACE")).to eq(0)
    end

    it "keeps the cancellation pending when cleanup fails and accepts a later cleanup" do
      coord = coordinator
      round = open_round(coord, "ROUND-CLEANUP-FAIL")

      coord.cancel_application(round.id)
      failed_cleanup = coord.finalize_callback(
        round.id,
        callback_id: "cleanup-failed",
        payload: Failure("cleanup worker unavailable")
      )
      successful_cleanup = coord.finalize_callback(
        round.id,
        callback_id: "cleanup-recovered",
        payload: { status: "cleaned" }
      )
      late_continue = coord.continue_callback(round.id, callback_id: "continue-after-cleanup")

      expect(failed_cleanup.kind).to eq(:cleanup_failed)
      expect(round.status).to eq(:cancel_requested)
      expect(successful_cleanup.kind).to eq(:canceled)
      expect(late_continue.kind).to eq(:canceled)
      expect(sequence.request_count("ROUND-CLEANUP-FAIL")).to eq(0)
    end

    it "preserves a confirmed issuance when cancellation cleanup arrives late" do
      coord = coordinator
      round = open_round(coord, "ROUND-CANCEL-AFTER-ISSUED")
      coord.continue_callback(round.id, callback_id: "continue-issued")

      cleanup = coord.finalize_callback(
        round.id,
        callback_id: "late-cancel-cleanup",
        payload: { cancelled: true }
      )
      report = coord.reconcile(round.id)

      expect(cleanup.kind).to eq(:cancel_after_issuance)
      expect(round.status).to eq(:issued)
      expect(round.confirmed_receipt.sequence_number).to eq(1)
      expect(report.discrepancies.map { |item| item[:code] }).to include(
        :cancellation_after_issuance
      )
      expect(sequence.request_count("ROUND-CANCEL-AFTER-ISSUED")).to eq(1)
    end
  end

  describe "generation fencing and safe retry" do
    it "discards an old ended value after a genuine first failure and formal retry" do
      failing_sequence = PeripheralSpecSequence.new(clock: clock)
      failing_sequence.script(Failure("sequence service 500"))
      coord = coordinator(sequence_service: failing_sequence)
      round = open_round(coord, "ROUND-RETRY", extra_input: { sequence_service: failing_sequence })

      first = coord.continue_callback(round.id, callback_id: "continue-failed-1")
      expect(first.kind).to eq(:failed)
      expect(first.error).to eq("sequence service 500")
      expect(round.status).to eq(:failed)
      expect(failing_sequence.request_count("ROUND-RETRY")).to eq(1)
      expect(failing_sequence.receipts_for_round("ROUND-RETRY")).to be_empty

      retried = coord.retry!(round.id, reason: "formal rerun after confirmed failure")
      expect(retried).to be_succeeded
      expect(round.generation).to eq(2)
      expect(round.confirmed_receipt.attempt).to eq(2)
      expect(round.confirmed_receipt.sequence_number).to eq(1)
      expect(failing_sequence.request_count("ROUND-RETRY")).to eq(2)
      expect(failing_sequence.receipts_for_round("ROUND-RETRY").map(&:sequence_number)).to eq([1])

      stale_old_value = coord.continue_callback(
        round.id,
        callback_id: "late-old-ended-callback",
        payload: {
          generation: 1,
          status: :issued,
          sequence_number: 999,
          receipt_number: "OLD-ENDED-999"
        }
      )
      redelivered_failed_callback = coord.continue_callback(
        round.id,
        callback_id: "continue-failed-1"
      )

      expect(stale_old_value).to be_stale
      expect(redelivered_failed_callback).to be_duplicate
      expect(redelivered_failed_callback.kind).to eq(:failed)
      expect(round.status).to eq(:issued)
      expect(round.confirmed_receipt.sequence_number).to eq(1)
      expect(failing_sequence.request_count("ROUND-RETRY")).to eq(2)
      expect(call_log.count_for("ROUND-RETRY", :allocate_sequence)).to eq(2)
    end

    it "records a real exception and allows a fresh generation retry" do
      flaky_sequence = PeripheralSpecSequence.new(clock: clock)
      flaky_sequence.script(RuntimeError.new("sequence connection reset"))
      coord = coordinator(sequence_service: flaky_sequence)
      round = open_round(coord, "ROUND-EXCEPTION", extra_input: { sequence_service: flaky_sequence })

      failed = coord.continue_callback(round.id, callback_id: "continue-exception")
      expect(failed.kind).to eq(:exception)
      expect(failed.error).to be_a(RuntimeError)
      expect(failed.error.message).to eq("sequence connection reset")
      expect(round.status).to eq(:failed)

      retried = coord.retry!(round.id)
      expect(retried).to be_succeeded
      expect(round.generation).to eq(2)
      expect(flaky_sequence.request_count("ROUND-EXCEPTION")).to eq(2)
      expect(round.confirmed_receipt.sequence_number).to eq(1)
    end

    it "refuses to retry a round that is not failed" do
      coord = coordinator
      round = open_round(coord, "ROUND-NO-RETRY")
      coord.continue_callback(round.id, callback_id: "continue-ok")

      expect { coord.retry!(round.id) }.to raise_error(Dry::Transaction::Peripheral::RetryNotAllowedError)
    end
  end

  describe "nested Dry::Transaction execution" do
    it "keeps one external sequence action across the nested boundary" do
      inner = issuance_transaction
      outer = Class.new do
        include Dry::Transaction

        step :run_nested_issuance

        def run_nested_issuance(input)
          input[:call_log].record(
            step: :outer_peripheral_stage,
            round_id: input[:round_id],
            attempt: input[:attempt_id]
          )
          input[:inner_transaction].call(input)
        end
      end.new

      coord = coordinator(transaction: outer)
      round = coord.open_round(
        application_id: "APP-NESTED",
        round_id: "ROUND-NESTED",
        input: {
          sequence_service: sequence,
          business_store: business_store,
          call_log: call_log,
          inner_transaction: inner
        }
      )

      outcome = coord.continue_callback(round.id, callback_id: "continue-nested")

      expect(outcome).to be_succeeded
      expect(call_log.step_names_for("ROUND-NESTED")).to eq([
        :outer_peripheral_stage,
        :allocate_sequence,
        :record_business_receipt
      ])
      expect(sequence.request_count("ROUND-NESTED")).to eq(1)
      expect(business_store.for_round("ROUND-NESTED").size).to eq(1)
    end
  end

  describe "reconciliation against external sequence records" do
    it "accepts an explicitly repeatable idempotent replay with the same sequence" do
      coord = coordinator
      round = open_round(coord, "ROUND-REPLAY")
      coord.continue_callback(round.id, callback_id: "continue-replay")

      key = "#{round.idempotency_key}:attempt-1"
      replay = sequence.issue(
        round_id: "ROUND-REPLAY",
        attempt_id: 1,
        idempotency_key: key,
        application_id: "APP-ROUND-REPLAY"
      )

      expect(replay.sequence_number).to eq(1)
      report = coord.reconcile("ROUND-REPLAY")

      expect(report.consistent?).to be(true)
      expect(report.duplicate_request_groups.size).to eq(1)
      expect(report.sequence_numbers).to eq([1])
    end

    it "flags a legacy duplicate pattern that produced distinct sequence numbers" do
      legacy_sequence = PeripheralSpecSequence.new(clock: clock, idempotent: false)
      coord = coordinator(sequence_service: legacy_sequence)
      round = open_round(coord, "ROUND-LEGACY-DUP", extra_input: { sequence_service: legacy_sequence })

      coord.continue_callback(round.id, callback_id: "continue-legacy")
      legacy_key = "#{round.idempotency_key}:attempt-1"
      legacy_sequence.issue(
        round_id: "ROUND-LEGACY-DUP",
        attempt_id: 1,
        idempotency_key: legacy_key,
        application_id: "APP-ROUND-LEGACY-DUP"
      )

      report = coord.reconcile("ROUND-LEGACY-DUP")
      codes = report.discrepancies.map { |item| item[:code] }

      expect(report.consistent?).to be(false)
      expect(codes).to include(:duplicate_requests_with_distinct_sequences)
      expect(codes).to include(:multiple_confirmed_sequence_numbers)
      expect(round.confirmed_receipt.sequence_number).to eq(1)
    end
  end

  describe "bounded state and resource reclamation" do
    it "reclaims expired canceled rounds and enforces the terminal LRU cap" do
      ledger = Dry::Transaction::Peripheral::Ledger.new(
        clock: clock,
        retention_ttl: 10,
        max_terminal_rounds: 5
      )
      coord = described_class.new(ledger: ledger, clock: clock)

      6.times do |index|
        id = "ROUND-CLEAN-#{index}"
        round = coord.open_round(application_id: "APP-CLEAN-#{index}", round_id: id)
        coord.cancel_application(round.id)
        coord.finalize_callback(round.id, callback_id: "cleanup-#{index}")
      end

      expect(ledger.rounds_size).to eq(5)
      expect(ledger.get("ROUND-CLEAN-0")).to be_nil
      expect(ledger.get("ROUND-CLEAN-5")).not_to be_nil

      clock.advance(11)
      removed = coord.reap!

      expect(removed).to eq(5)
      expect(ledger.rounds_size).to eq(0)
    end

    it "keeps the normal success hot path bounded without scanning active rounds" do
      fast_transaction = Class.new do
        include Dry::Transaction

        step :issue

        def issue(input)
          receipt = Dry::Transaction::Peripheral::Receipt.new(
            round_id: input[:round_id],
            attempt: input[:attempt_id],
            sequence_number: input[:index],
            receipt_number: "FAST-#{input[:index]}",
            idempotency_key: input[:idempotency_key],
            status: :issued
          )
          Success(input.merge(receipt: receipt))
        end
      end.new

      ledger = Dry::Transaction::Peripheral::Ledger.new(
        clock: clock,
        retention_ttl: 3_600,
        max_terminal_rounds: nil
      )
      coord = described_class.new(transaction: fast_transaction, ledger: ledger, clock: clock)

      200.times do |index|
        round = coord.open_round(
          application_id: "APP-FAST",
          round_id: "ROUND-FAST-#{index}",
          input: { index: index + 1 }
        )
        outcome = coord.continue_callback(round.id, callback_id: "fast-#{index}")
        expect(outcome).to be_succeeded
      end

      expect(ledger.rounds_size).to eq(200)
      expect(coord.stats[:successful_continuations]).to eq(200)
      expect(coord.stats[:status_counts][:issued]).to eq(200)
    end
  end

  describe "errors" do
    describe Dry::Transaction::Peripheral::InMemorySequenceService do
      it "keeps request evidence separate from allocated sequences" do
        service = Dry::Transaction::Peripheral::InMemorySequenceService.new(clock: clock)
        key = "round:attempt-1"

        first = service.issue(
          round_id: "ROUND-SERVICE",
          attempt_id: 1,
          idempotency_key: key,
          application_id: "APP-SERVICE"
        )
        replay = service.issue(
          round_id: "ROUND-SERVICE",
          attempt_id: 1,
          idempotency_key: key,
          application_id: "APP-SERVICE"
        )

        expect(first.sequence_number).to eq(1)
        expect(replay).to eq(first)
        expect(service.requests_for_round("ROUND-SERVICE").size).to eq(2)
        expect(service.requests_for_round("ROUND-SERVICE").last.duplicate).to be(true)
        expect(service.receipts_for_round("ROUND-SERVICE").size).to eq(1)

        service.fail_next!
        failed = service.issue(
          round_id: "ROUND-SERVICE",
          attempt_id: 2,
          idempotency_key: "round:attempt-2"
        )
        expect(failed).to be_failure
        expect(service.receipts_for_round("ROUND-SERVICE").size).to eq(1)
      end
    end

    it "raises for an unknown round" do
      coord = coordinator
      expect { coord.continue_callback("missing") }.to raise_error(
        Dry::Transaction::Peripheral::RoundNotFoundError
      )
    end

    it "routes callback aliases through the public callback entry point" do
      coord = coordinator
      round = open_round(coord, "ROUND-ROUTER")

      outcome = coord.receive_callback(
        :resume,
        round_id: round.id,
        callback_id: "router-continue"
      )

      expect(outcome).to be_succeeded
      expect(sequence.request_count("ROUND-ROUTER")).to eq(1)
    end
  end
end
