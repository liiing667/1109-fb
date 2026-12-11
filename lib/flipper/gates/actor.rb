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

        if context.all_actors
          # A joint check requires every participant to currently qualify, so
          # stop as soon as one participant is missing from the enabled set.
          context.actors.all? { |actor| enabled_actors.include?(actor.value) }
        else
          # Historical behavior: open when any participant matches.
          context.actors.any? do |actor|
            enabled_actors.include?(actor.value)
          end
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
