module Flipper
  module Gates
    class Actor < Gate
      # Internal: The name of the gate. Used for instrumentation, etc.
      def name
        :actor
      end

      # Internal: Name converted to value safe for adapter.
      def key
        :actors
      end

      def data_type
        :set
      end

      def enabled?(value)
        !value.empty?
      end

      # Internal: Checks if the gate is open for an actor.
      #
      # Returns true if gate open for actor, false if not.
      def open?(context)
        return false unless context.actors?

        enabled_actors = context.values.actors
        return false if enabled_actors.empty?

        context.actors.any? do |actor|
          # An actor can be known by several identifiers over time (card
          # or number changes). Consent recorded under any of them counts
          # for the same actor, while the stored records keep whichever
          # identifier was presented at the time.
          values = actor.respond_to?(:values) ? actor.values : [actor.value]
          values.any? { |value| enabled_actors.include?(value) }
        end
      end

      def wrap(actor)
        Types::Actor.wrap(actor)
      end

      def protects?(actor)
        Types::Actor.wrappable?(actor)
      end
    end
  end
end
