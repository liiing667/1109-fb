# frozen_string_literal: true

require 'dentaku/trace'

module Dentaku
  module AST
    # Mixed into every AST node. All helpers are no-ops when the running
    # evaluation has no trace attached, so ordinary (untraced) evaluation keeps
    # its exact behaviour and allocation profile.
    #
    # Every helper only *reports* a value the node has already computed; none
    # of them evaluate a child node, which is what guarantees unexecuted
    # branches are never re-evaluated for the sake of the explanation.
    module Tracing
      private

      def trace(context)
        Dentaku::Trace.from(context)
      end

      def traced?(context)
        context.key?(Dentaku::Trace::CONTEXT_KEY)
      end

      def record(context, type, **details)
        trace(context)&.record(type, **details)
      end

      # Describe a node that was *not* evaluated, using only its static shape.
      # Deliberately never calls #value, so describing a skipped branch cannot
      # trigger the side effects or errors it was skipped to avoid.
      def describe(node)
        node.respond_to?(:to_s) ? node.to_s : node.class.name
      end
    end
  end
end
