module Flipper
  module Gates
    class Group < Gate
      # Internal: The name of the gate. Used for instrumentation, etc.
      def name
        :group
      end

      # Internal: Name converted to value safe for adapter.
      def key
        :groups
      end

      def data_type
        :set
      end

      def enabled?(value)
        !value.empty?
      end

      # Internal: Checks if the gate is open for a thing.
      #
      # Returns true if gate open for thing, false if not.
      def open?(context)
        return false unless context.actors?

        if context.all_actors
          # Every participant must currently match at least one enabled group.
          context.actors.all? do |actor|
            context.values.groups.any? do |name|
              context.group_resolver.group(name).match?(actor, context)
            end
          end
        else
          context.values.groups.any? do |name|
            context.actors.any? do |actor|
              context.group_resolver.group(name).match?(actor, context)
            end
          end
        end
      end

      def wrap(thing)
        Types::Group.wrap(thing)
      end

      def protects?(thing)
        thing.is_a?(Types::Group) || thing.is_a?(Symbol)
      end
    end
  end
end
