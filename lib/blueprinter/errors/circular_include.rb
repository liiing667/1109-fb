# frozen_string_literal: true

require 'blueprinter/blueprinter_error'

module Blueprinter
  module Errors
    # Raised when a view's +include_view+ chain loops back on itself.
    class CircularInclude < BlueprinterError
      # @param cycle [Array<Symbol>] the view names forming the loop,
      #   starting and ending with the same view
      def initialize(cycle)
        chain = cycle.map(&:inspect).join(' -> ')
        super("Circular include_view dependency detected: #{chain}")
      end
    end
  end
end
