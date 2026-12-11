# frozen_string_literal: true

require "dry/transaction/receipt"
require "dry/transaction/report"
require "dry/transaction/snapshot"

module Dry
  module Transaction
    # State for one execution of a transaction.
    #
    # The current run is stored in a thread-local stack. This keeps nested
    # transactions and concurrent calls independent without adding shared
    # mutable state to Step objects.
    #
    # @api public
    class Run
      THREAD_KEY = :__dry_transaction_run_stack__

      class << self
        def with(run)
          stack = (Thread.current[THREAD_KEY] ||= [])
          stack << run
          yield
        ensure
          stack.pop
          Thread.current[THREAD_KEY] = nil if stack.empty?
        end

        def current
          stack = Thread.current[THREAD_KEY]
          stack&.last
        end

        def snapshot(value)
          Snapshot.call(value)
        end
      end

      attr_reader :transaction
      attr_reader :input
      attr_reader :run_id
      attr_reader :receipts
      attr_reader :result
      attr_reader :raw_result

      def initialize(transaction:, input:)
        @transaction = transaction
        @run_id = object_id
        @input = Snapshot.call(input)
        @receipts = []
        @receipt_mutex = Mutex.new
        @result = nil
      end

      def start_receipt(step, args)
        receipt = Receipt.new(
          step_name: step.name,
          policy: step.policy,
          input: Snapshot.call(args[0]),
          timeout: step.timeout,
          run_id: run_id,
          call_args: Snapshot.call(args[1..] || [])
        ).start

        @receipt_mutex.synchronize { receipts << receipt }
        receipt
      end

      def finish(result, raw_result: result)
        @result = result
        @raw_result = raw_result
        self
      end

      def report
        Report.new(
          transaction: transaction,
          input: input,
          result: result,
          receipts: receipts,
          run_id: run_id
        )
      end

      def receipt(step_name)
        receipts.reverse.find { |item| item.step_name == step_name }
      end

      def memoizer
        transaction.observation_memoizer
      end

      def inspect
        "#<Dry::Transaction::Run steps=#{receipts.size} result=#{result.inspect}>"
      end
    end
  end
end
