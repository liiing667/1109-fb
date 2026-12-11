# frozen_string_literal: true

module Dry
  module Transaction
    module Peripheral
      # Deep-copies plain data carried by callbacks and transaction inputs.
      #
      # External services, clocks and other collaborators are returned as-is;
      # they are not business data and must retain their object identity.
      module Snapshot
        module_function

        def call(value, seen = {})
          case value
          when NilClass, TrueClass, FalseClass, Numeric, Symbol, Proc, Method
            value
          when String
            value.dup
          when Hash
            return value if seen.key?(value.object_id)

            seen[value.object_id] = true
            value.each_with_object({}) do |(key, item), copy|
              copy[call(key, seen)] = call(item, seen)
            end
          when Array
            return value if seen.key?(value.object_id)

            seen[value.object_id] = true
            value.map { |item| call(item, seen) }
          else
            value
          end
        end
      end
    end
  end
end
