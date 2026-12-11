module LightService
  module Organizer
    module ScopedReducable
      def scoped_reduce(organizer, ctx, steps)
        ctx.reset_skip_remaining! unless ctx.failure? || ctx.skip_all_remaining?
        scope = LightService::Context.make_scope(ctx)
        scope = organizer.with(scope).reduce([steps])
        ctx = ctx.merge_scope!(scope)
        ctx.reset_skip_remaining! unless ctx.failure? || ctx.skip_all_remaining?

        ctx
      end
    end
  end
end
