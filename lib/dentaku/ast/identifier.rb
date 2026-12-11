require_relative '../exceptions'
require 'dentaku/string_casing'

module Dentaku
  module AST
    class Identifier < Node
      include StringCasing
      attr_reader :identifier, :case_sensitive

      def initialize(token, options = {})
        @case_sensitive = options.fetch(:case_sensitive, false)
        @identifier = standardize_case(token.value)
      end

      def value(context = {})
        unless context.key?(identifier)
          record(context, :identifier,
                 name: identifier, value: nil, source: :unbound, bound: false)
          raise UnboundVariableError.new([identifier]),
                "no value provided for variables: #{identifier}"
        end

        v = context[identifier]

        case v
        when Node
          # a stored formula: the name resolves to another AST that is itself
          # evaluated, so record the eventual value, not the node object
          value = v.value(context)
          context[identifier] = value if Dentaku.cache_identifier?
          record_read(context, value, :formula)
          value
        when Proc
          # a lazily supplied value: keep the side effect in its existing
          # scope and record what the proc produced
          value = v.call
          record_read(context, value, :proc)
          value
        else
          source = (trace(context) && trace(context).scope_level.positive?) ? :binding : :external
          record_read(context, v, source)
          v
        end
      end

      def dependencies(context = {})
        context.key?(identifier) ? dependencies_of(context[identifier], context) : [identifier]
      end

      def accept(visitor)
        visitor.visit_identifier(self)
      end

      def to_s
        identifier.to_s
      end

      private

      def dependencies_of(node, context)
        node.respond_to?(:dependencies) ? node.dependencies(context) : []
      end

      def record_read(context, value, source)
        record(context, :identifier,
               name: identifier, value: value, source: source, bound: true)
      end
    end
  end
end
