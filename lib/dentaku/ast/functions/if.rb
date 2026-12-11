require_relative '../function'

module Dentaku
  module AST
    class If < Function
      attr_reader :predicate, :left, :right

      def self.min_param_count
        3
      end

      def self.max_param_count
        3
      end

      def initialize(predicate, left, right)
        @predicate = predicate
        @left      = left
        @right     = right
      end

      def args
        [predicate, left, right]
      end

      def value(context = {})
        condition = predicate.value(context)

        if condition
          chosen, unchosen = left, right
          choice = :then
        else
          chosen, unchosen = right, left
          choice = :else
        end

        if traced?(context)
          record(context, :branch,
                 construct: :if, choice: choice,
                 predicate: describe(predicate), predicate_value: condition,
                 taken: describe(chosen))
          record(context, :skipped,
                 construct: :if, branch: choice == :then ? :else : :then,
                 node: describe(unchosen), reason: :short_circuit)
        end

        chosen.value(context)
      end

      def node_type
        :condition
      end

      def type
        left.type
      end

      def dependencies(context = {})
        return all_arg_dependencies(context) if static_mode?(context) || !predicate.pure?

        predicate.value(context) ? left.dependencies(context) : right.dependencies(context)
      rescue Dentaku::Error
        all_arg_dependencies(context)
      end

      private

      def all_arg_dependencies(context)
        args.flat_map { |arg| arg.dependencies(context) }.uniq
      end
    end
  end
end

Dentaku::AST::Function.register_class(:if, Dentaku::AST::If)
