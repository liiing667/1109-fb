# frozen_string_literal: true

module Dry
  module Transaction
    # A per-run reconciliation report.
    #
    # It contains the conventions declared by the transaction, every actual
    # invocation (including reused observations), and the public result for
    # that run. The report is immutable after the run has finished, so another
    # concurrent run cannot replace its input or receipts.
    #
    # @api public
    class Report
      attr_reader :input
      attr_reader :run_id
      attr_reader :result
      attr_reader :receipts
      attr_reader :conventions

      def initialize(transaction:, input:, result:, receipts:, run_id: nil)
        @input = input
        @run_id = run_id
        @result = result
        @receipts = receipts.dup.freeze
        @conventions = build_conventions(transaction)
        freeze
      end

      def status
        result.success? ? :succeeded : :failed
      end

      def succeeded?
        result.success?
      end

      def failed?
        result.failure?
      end

      # The main result is confirmed only when every required step reached a
      # successful terminal state.
      def confirmed?
        succeeded? && conventions
          .select { |entry| entry[:policy] == :required }
          .all? { |entry| receipts.any? { |receipt| receipt.step_name == entry[:name] && receipt.confirmed? } }
      end

      # Optional failures/timeouts, and any failed main result, remain
      # independently inspectable.
      def actionable?
        failed? || !confirmed? || receipts.any?(&:actionable?)
      end

      def invocations
        receipts
      end

      def policies
        conventions.each_with_object({}) do |entry, result|
          result[entry[:name]] = entry[:policy]
        end
      end

      # Receipts backed by an actual operation invocation.
      def actual_invocations
        receipts.select(&:invoked?)
      end

      # Receipts served from the confirmed-observation cache.
      def reused_observations
        receipts.select(&:reused?)
      end

      # Required declarations that never produced a receipt because execution
      # stopped before reaching them.
      def missing_required
        conventions.select do |entry|
          entry[:policy] == :required &&
            receipts.none? { |receipt| receipt.step_name == entry[:name] }
        end
      end

      def receipt(step_name)
        receipts.reverse.find { |item| item.step_name == step_name }
      end

      def to_h
        {
          input: input,
          run_id: run_id,
          result: result,
          status: status,
          confirmed: confirmed?,
          actionable: actionable?,
          conventions: conventions,
          policies: policies,
          invocations: receipts.map(&:to_h),
          actual_invocations: actual_invocations.map(&:to_h),
          reused_observations: reused_observations.map(&:to_h),
          missing_required: missing_required
        }
      end

      def [](key)
        to_h[key]
      end

      def inspect
        "#<Dry::Transaction::Report status=#{status.inspect} " \
          "confirmed=#{confirmed?} invocations=#{receipts.size}>"
      end

      private

      def build_conventions(transaction)
        transaction.steps.map do |step|
          {name: step.name, policy: step.policy, timeout: step.timeout}
        end.freeze
      end
    end
  end
end
