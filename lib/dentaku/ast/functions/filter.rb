require_relative './enum'

module Dentaku
  module AST
    class Filter < Enum
      def value(context = {})
        collection      = Array(@args[0].value(context))
        item_identifier = @args[1].identifier
        expression      = @args[2]

        collection.select do |item_value|
          inner = context.merge(
            FlatHash.from_hash_with_intermediates(item_identifier => item_value)
          )
          trace = trace(context)
          trace ? trace.with_scope { expression.value(inner) } : expression.value(inner)
        end
      end
    end
  end
end

Dentaku::AST::Function.register_class(:filter, Dentaku::AST::Filter)
