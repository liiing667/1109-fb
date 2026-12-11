require 'zlib'

module Flipper
  module Gates
    class PercentageOfActors < Gate
      # Internal: The name of the gate. Used for instrumentation, etc.
      def name
        :percentage_of_actors
      end

      # Internal: Name converted to value safe for adapter.
      def key
        :percentage_of_actors
      end

      def data_type
        :integer
      end

      def enabled?(value)
        value > 0
      end

      # Private: this constant is used to support up to 3 decimal places
      # in percentages.
      SCALING_FACTOR = 1_000
      private_constant :SCALING_FACTOR

      # Internal: Checks if the gate is open for one or more actors.
      #
      # Returns true if gate open for any actors, false if not.
      def open?(context)
        return false unless context.actors?

        percentage = context.values.percentage_of_actors
        return false if percentage <= 0
        return true if percentage >= 100

        actors = context.actors
        if context.all_actors
          # Each participant is bucketed independently, exactly like the
          # single-actor path, and the gate is open only when every
          # participant lands in the rollout.
          return actors.all? do |actor|
            bucket(context.feature_name, actor.value) < percentage * SCALING_FACTOR
          end
        end

        id = if actors.size == 1
          "#{context.feature_name}#{actors.first.value}"
        else
          "#{context.feature_name}#{actors.map(&:value).sort.join}"
        end
        # NOTE: `crc32 % 100_000` has a tiny modulo bias (2**32 is not a
        # multiple of 100_000, so buckets 0..67_295 are ~0.0023% over-
        # represented). This is intentionally left as-is: the bias is
        # negligible, and any "fix" changes the hash-to-bucket mapping,
        # which would re-bucket essentially every actor on upgrade and
        # silently flip who is enabled. Stable, deterministic bucketing
        # matters far more here than perfect uniformity. Do not change.
        Zlib.crc32(id) % (100 * SCALING_FACTOR) < percentage * SCALING_FACTOR
      end

      private

      # Internal: The stable rollout bucket (0..99_999) for one actor value.
      # Kept identical to the historical single-actor id construction so a solo
      # participant keeps the exact same bucket it always had.
      def bucket(feature_name, actor_value)
        Zlib.crc32("#{feature_name}#{actor_value}") % (100 * SCALING_FACTOR)
      end

      def protects?(thing)
        thing.is_a?(Types::PercentageOfActors)
      end
    end
  end
end
