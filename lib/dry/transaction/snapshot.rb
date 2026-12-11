# frozen_string_literal: true

module Dry
  module Transaction
    # Creates an isolated copy of the values carried by a step invocation.
    #
    # Transaction inputs are frequently mutable hashes. A report must describe
    # the input seen by a particular invocation, even when a later operation
    # mutates the same object or another transaction is running concurrently.
    #
    # @api private
    module Snapshot
      module_function

      def call(value, seen = {})
        case value
        when NilClass, TrueClass, FalseClass, Numeric, Symbol
          value
        when String
          value.dup
        when Hash
          return value if seen[value.object_id]

          seen[value.object_id] = true
          value.each_with_object({}) do |(key, item), copy|
            copy[call(key, seen)] = call(item, seen)
          end
        when Array
          return value if seen[value.object_id]

          seen[value.object_id] = true
          value.map { |item| call(item, seen) }
        else
          value.dup
        end
      rescue StandardError
        value
      end
    end
  end
end
