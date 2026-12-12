module Flipper
  module Types
    class Actor < Type
      def self.wrappable?(actor)
        return false if actor.nil?
        actor.respond_to?(:flipper_id)
      end

      attr_reader :actor

      def initialize(actor)
        raise ArgumentError, 'actor cannot be nil' if actor.nil?

        unless actor.respond_to?(:flipper_id)
          raise ArgumentError, "#{actor.inspect} must respond to flipper_id, but does not"
        end

        @actor = actor
        @value = actor.flipper_id.to_s
      end

      # Public: All the identifier values this actor is known by, current
      # identifier first. Actors whose identifier never changes have just
      # one value, which keeps the historical single-identifier behavior.
      #
      # The actors gate matches consent recorded under any of these
      # values, and Feature#disable_actor withdraws every one of them
      # from a single feature.
      def values
        @values ||= begin
          previous = @actor.respond_to?(:previous_flipper_ids) ? @actor.previous_flipper_ids : []
          ([value] + Array(previous).compact.map(&:to_s)).uniq
        end
      end

      def respond_to?(*args)
        super || @actor.respond_to?(*args)
      end

      if RUBY_VERSION >= '3.0'
        def method_missing(name, *args, **kwargs, &block)
          @actor.send name, *args, **kwargs, &block
        end
      else
        def method_missing(name, *args, &block)
          @actor.send name, *args, &block
        end
      end
    end
  end
end
