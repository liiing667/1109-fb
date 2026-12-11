# frozen_string_literal: true

require "dry/transaction/step_failure"
require "dry/transaction/step_adapter"
require "dry/transaction/run"
require "dry/transaction/errors"
require "timeout"

module Dry
  module Transaction
    # @api private
    class Step
      UNDEFINED = Object.new.freeze
      RETURN = -> x { x }

      include Dry::Events::Publisher[name || object_id]
      include Dry::Monads[:result]

      register_event(:step)
      register_event(:step_succeeded)
      register_event(:step_failed)
      register_event(:step_cached)

      attr_reader :adapter
      attr_reader :adapter_name
      attr_reader :name
      attr_reader :operation_name
      attr_reader :call_args

      def initialize(
        adapter:,
        name:,
        operation_name:,
        options:,
        operation: nil,
        call_args: [],
        adapter_name: nil
      )
        @adapter = StepAdapter[adapter, operation,
          {**options, step_name: name, operation_name: operation_name}]
        @adapter_name = adapter_name
        @name = name
        @operation_name = operation_name
        @call_args = call_args
      end
      # rubocop:enable Metrics/ParameterLists

      def with(operation: UNDEFINED, call_args: UNDEFINED)
        return self if operation == UNDEFINED && call_args == UNDEFINED

        new_operation = operation == UNDEFINED ? adapter.operation : operation
        new_call_args = call_args == UNDEFINED ? self.call_args : Array(call_args)

        self.class.new(
          adapter: adapter,
          adapter_name: adapter_name,
          name: name,
          operation_name: operation_name,
          operation: new_operation,
          options: adapter.options,
          call_args: new_call_args
        )
      end

      def call(input, continue = RETURN, run: nil)
        args = [input, *call_args]
        run ||= Run.current
        receipt = run&.start_receipt(self, args)

        if memoizable?(run)
          return call_memoized(input, args, continue, run, receipt)
        end

        invoke(input, args, continue, receipt)
      rescue StepTimeoutError => exception
        handle_timeout(input, args, continue, receipt, exception)
      rescue Timeout::Error
        handle_timeout(
          input,
          args,
          continue,
          receipt,
          StepTimeoutError.new(name, timeout)
        )
      end

      def policy
        return :required if required_option == true
        return :optional if required_option == false
        return :optional if optional_option == true
        return :required if optional_option == false
        return :required if strict_option == true
        return :optional if strict_option == false
        return :required if truthy_option?(:mandatory)
        return :optional if truthy_option?(:ignore_failure)

        adapter_name&.to_sym == :tee ? :optional : :required
      end

      def required?
        policy == :required
      end

      def optional?
        !required?
      end

      def timeout
        value = adapter.options[:timeout] ||
          adapter.options[:deadline] ||
          adapter.options[:step_timeout]

        if value.nil? && adapter_name&.to_sym == :tee
          value = adapter.options[:tee_timeout] ||
            adapter.options[:side_effect_timeout] ||
            adapter.options[:observation_timeout]
        end

        return nil if value.nil?
        return value if value.is_a?(Numeric)

        raise ArgumentError, "step +#{name}+ requires a numeric timeout"
      end

      def memoize?
        adapter_name&.to_sym == :tee &&
          !!(
            adapter.options[:memoize] ||
            adapter.options[:cache] ||
            adapter.options[:memoized] ||
            adapter.options[:reuse] ||
            adapter.options[:reuse_confirmed]
          )
      end

      def with_broadcast(args)
        event_args = Run.snapshot(args)
        publish(:step, step_name: name, args: event_args)

        yield.fmap { |value|
          publish(:step_succeeded, step_name: name, args: event_args, value: value)
          value
        }.or { |value|
          Failure(
            StepFailure.(self, value) {
              publish(:step_failed, step_name: name, args: event_args, value: value)
            }
          )
        }
      end

      def internal?
        !external?
      end

      def external?
        !!operation_name
      end

      def arity
        adapter.operation.arity
      end

      def operation
        adapter.operation
      end

      private

      def invoke(input, args, continue, receipt)
        if adapter.yields?
          result = with_timeout { with_broadcast(args) { adapter.(args, &continue) } }
          receipt&.finish(result)
          result
        else
          result = with_timeout { with_broadcast(args) { adapter.(args) } }
          receipt&.finish(result)
          continue.(result)
        end
      end

      def call_memoized(input, args, continue, run, receipt)
        key = memo_key(args)
        hit, result = with_timeout do
          run.memoizer.fetch(key, cache_if: ->(value) { value.success? }) do
            with_broadcast(args) { adapter.(args) }
          end
        end

        if hit
          receipt&.reused!(input)
          publish(:step_cached, step_name: name, args: Run.snapshot(args), value: input)
          return continue.(Success(input))
        end

        receipt&.finish(result)
        continue.(result)
      end

      def handle_timeout(input, args, continue, receipt, exception)
        receipt&.timed_out!(exception)
        evidence_args = if receipt
                          [receipt.input, *Run.snapshot(args[1..])]
                        else
                          Run.snapshot(args)
                        end

        publish(
          :step_failed,
          step_name: name,
          args: evidence_args,
          value: exception
        )

        if optional?
          continue.(Success(input))
        else
          continue.(
            Failure(
              StepFailure.(self, exception) {
                # Failure was already published above with the timeout evidence.
              }
            )
          )
        end
      end

      def with_timeout
        limit = timeout
        return yield if limit.nil?

        Timeout.timeout(limit) { yield }
      end

      def memoizable?(run)
        !run.nil? && memoize? && !adapter.yields?
      end

      def memo_key(args)
        [name, *Run.snapshot(args)]
      end

      def required_option
        option_value(:required)
      end

      def optional_option
        option_value(:optional)
      end

      def strict_option
        option_value(:strict)
      end

      def option_value(key)
        return nil unless adapter.options.key?(key)

        !!adapter.options[key]
      end

      def truthy_option?(key)
        adapter.options.key?(key) && !!adapter.options[key]
      end
    end
  end
end
