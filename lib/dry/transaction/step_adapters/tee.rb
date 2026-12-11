# frozen_string_literal: true

module Dry
  module Transaction
    class StepAdapters
      # @api private
      class Tee
        include Dry::Monads[:result]

        def call(operation, options, args)
          result = operation.(*args)

          if required?(options)
            return result if failure_result?(result)
            return Failure(args[0]) if result == false
          end

          Success(args[0])
        end

        private

        def required?(options)
          return !!options[:required] if options.key?(:required)
          return !options[:optional] if options.key?(:optional)
          return !!options[:strict] if options.key?(:strict)
          return !!options[:mandatory] if options.key?(:mandatory)
          return !options[:ignore_failure] if options.key?(:ignore_failure)

          false
        end

        def failure_result?(result)
          result.is_a?(Dry::Monads::Result) && result.failure?
        end

      end

      register :tee, Tee.new
    end
  end
end
