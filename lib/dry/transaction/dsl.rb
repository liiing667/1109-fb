# frozen_string_literal: true

module Dry
  module Transaction
    class DSL < Module
      def initialize(step_adapters:, default_options: {})
        super()
        @step_adapters = step_adapters
        @default_options = default_options

        define_steps
        define_dsl(default_options)
      end

      def inspect
        "Dry::Transaction::DSL(#{@step_adapters.keys.sort.join(", ")})"
      end

      private

      def define_steps
        module_eval do
          define_method(:steps) do
            @steps ||= []
          end
        end
      end

      def define_dsl(default_options)
        module_exec(@step_adapters, default_options) do |step_adapters, defaults|
          define_method(:transaction_options) { defaults }

          step_adapters.each do |adapter_name, adapter|
            define_method(adapter_name) do |step_name, with: nil, **options|
              operation_name = with

              steps << Step.new(
                adapter: adapter,
                adapter_name: adapter_name,
                name: step_name,
                operation_name: operation_name,
                operation: nil, # operations are resolved only when transactions are instantiated
                options: defaults.merge(options)
              )
            end
          end
        end
      end
    end
  end
end
