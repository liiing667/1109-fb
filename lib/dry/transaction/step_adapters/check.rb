# frozen_string_literal: true

module Dry
  module Transaction
    class StepAdapters
      # @api private
      class Check
        include Dry::Monads[:result]

        def call(operation, options, args)
          input = args[0]
          res = operation.(*args)
          return Success(input) if res == true || success_result?(res)
          return Success(input) if optional?(options)

          if options[:preserve_failure] && failure_result?(res)
            res
          else
            Failure(input)
          end
        end

        private

        def optional?(options)
          return !options[:required] if options.key?(:required)
          return !!options[:optional] if options.key?(:optional)
          return !options[:strict] if options.key?(:strict)
          return !options[:mandatory] if options.key?(:mandatory)
          return !!options[:ignore_failure] if options.key?(:ignore_failure)

          false
        end

        def success_result?(result)
          result.is_a?(Dry::Monads::Result) && result.success?
        end

        def failure_result?(result)
          result.is_a?(Dry::Monads::Result) && result.failure?
        end
      end

      register :check, Check.new
    end
  end
end
