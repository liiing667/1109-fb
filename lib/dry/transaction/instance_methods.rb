# frozen_string_literal: true

require "dry/transaction/result_matcher"
require "dry/transaction/stack"
require "dry/transaction/run"
require "dry/transaction/memoizer"

module Dry
  module Transaction
    module InstanceMethods
      include Dry::Monads[:result]

      attr_reader :steps
      attr_reader :operations
      attr_reader :listeners
      attr_reader :stack

      def initialize(steps: self.class.steps, listeners: nil, **operations)
        @steps = steps.map { |step|
          operation = resolve_operation(step, **operations)
          step.with(operation: operation)
        }
        @operations = operations
        @stack = Stack.new(@steps)
        @observation_memoizer = Memoizer.new(max_entries: memoizer_max_entries)
        subscribe(listeners) unless listeners.nil?
      end

      def call(input = nil, &block)
        run = execute(input)

        if block
          ResultMatcher.(run.raw_result, &block)
        else
          run.result
        end
      end

      # Executes the transaction and returns both the normal result and the
      # reconciliation report for this run.
      def call_with_report(input = nil)
        run = execute(input)
        [run.result, run.report]
      end

      # Executes the transaction and returns its Run object.
      def run(input = nil)
        execute(input)
      end

      # The most recent run on the current thread. Concurrent callers do not
      # overwrite each other's observations.
      def last_run
        runs = Thread.current[:__dry_transaction_last_runs__]
        runs && runs[object_id]
      end

      def last_report
        last_run&.report
      end

      def report
        last_report
      end

      def receipts
        last_run ? last_run.receipts.dup : []
      end

      # @api private
      def observation_memoizer
        @observation_memoizer
      end

      def subscribe(listeners)
        @listeners = listeners

        if listeners.is_a?(Hash)
          listeners.each do |step_name, listener|
            steps.detect { |step| step.name == step_name }.subscribe(listener)
          end
        else
          steps.each do |step|
            step.subscribe(listeners)
          end
        end
      end

      def with_step_args(**step_args)
        assert_valid_step_args(step_args)

        new_steps = steps.map { |step|
          if step_args[step.name]
            step.with(call_args: step_args[step.name])
          else
            step
          end
        }

        self.class.new(steps: new_steps, listeners: listeners, **operations)
      end

      private

      def execute(input)
        assert_step_arity

        run = Run.new(transaction: self, input: input)
        raw_result = Run.with(run) { stack.(Success(input)) }

        public_result = raw_result.or { |step_failure|
          # Unwrap the value from the StepFailure and return it directly
          Failure(step_failure.value)
        }

        run.finish(public_result, raw_result: raw_result)
        remember_run(run)
        run
      end

      def remember_run(run)
        runs = (Thread.current[:__dry_transaction_last_runs__] ||= {})
        runs[object_id] = run
      end

      def memoizer_max_entries
        options = self.class.respond_to?(:transaction_options) ? self.class.transaction_options : {}
        options[:max_cache_entries] || options[:cache_size] || 256
      end

      def respond_to_missing?(name, _include_private = false)
        steps.any? { |step| step.name == name }
      end

      def method_missing(name, *args, &block)
        step = steps.detect { |s| s.name == name }
        super unless step

        operation = operations[step.name]
        unless operation
          raise NotImplementedError,
            "no operation +#{step.operation_name}+ defined for step +#{step.name}+"
        end

        operation.(*args, &block)
      end

      def resolve_operation(step, **operations)
        if step.internal? && operations[step.name]
          operations[step.name]
        elsif local_step_method?(step.name)
          method(step.name)
        elsif operations[step.name].respond_to?(:call)
          operations[step.name]
        elsif operations[step.name]
          raise InvalidStepError, step.name
        else
          raise MissingStepError, step.name
        end
      end

      def local_step_method?(name)
        return false unless methods.include?(name) || private_methods.include?(name)

        method(name).owner != InstanceMethods
      end

      def assert_valid_step_args(step_args)
        step_args.each_key do |step_name|
          unless steps.any? { |step| step.name == step_name }
            raise ArgumentError, "+#{step_name}+ is not a valid step name"
          end
        end
      end

      def assert_step_arity
        steps.each do |step|
          num_args_required = step.arity >= 0 ? step.arity : ~step.arity
          num_args_supplied = step.call_args.length + 1 # add 1 for main `input`

          if num_args_required > num_args_supplied
            raise ArgumentError, "not enough arguments supplied for step +#{step.name}+"
          end
        end
      end
    end
  end
end
