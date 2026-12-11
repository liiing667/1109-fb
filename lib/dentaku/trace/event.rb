# frozen_string_literal: true

module Dentaku
  class Trace
    # A single piece of evaluation evidence.
    #
    # Types:
    #   :identifier -- an Identifier resolved a read; details carries
    #     :name, :value and :source (:external, :formula, :proc or :binding)
    #   :branch     -- an IF / CASE selected (or fell through) a branch
    #   :skipped    -- an operand / branch was not evaluated due to
    #     short-circuiting
    Event = Struct.new(:sequence, :type, :details) do
      def to_h
        { sequence: sequence, type: type }.merge(details)
      end

      def name
        details[:name]
      end

      def value
        details[:value]
      end
    end
  end
end
