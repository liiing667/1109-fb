module LightService
  module Organizer
    class WithCallback
      extend ScopedReducable

      def self.run(organizer, action, steps)
        lambda do |ctx|
          return ctx if ctx.stop_processing?

          # This will only allow 2 level deep nesting of callbacks
          previous_callback = ctx[:callback]

          ctx[:callback] = callback_for(organizer, steps)
          run_action(ctx, action, previous_callback)
        end
      end

      def self.callback_for(organizer, steps)
        lambda do |callback_context|
          scoped_reduce(organizer, callback_context, steps)
        end
      end

      def self.run_action(ctx, action, previous_callback)
        ctx = action.execute(ctx)
        ctx
      ensure
        # Restore the enclosing callback even when the action, a nested
        # callback, or a takeover throw exits through an exception.
        ctx[:callback] = previous_callback
      end
    end
  end
end
