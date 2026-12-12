# frozen_string_literal: true

# Provides a shortcut from views to the rendering method.
module PublicActivity
  # Module extending ActionView::Base and adding `render_activity` helper.
  module ViewHelpers
    require_relative 'trackable_preloader'

    # View helper for rendering an activity, calls {PublicActivity::Activity#render} internally.
    def render_activity activities, options = {}
      if activities.is_a? PublicActivity::Activity
        options = options.dup
        preload_trackables(activities, options)
        activities.render self, options
      elsif activities.respond_to?(:map)
        # depend on ORMs to fetch as needed
        # maybe we can support Postgres streaming with this?
        options = options.dup
        preload_trackables(activities, options)
        activities.map { |activity| activity.render self, options.dup }.join.html_safe
      end
    end
    alias_method :render_activities, :render_activity

    # Helper for setting content_for in activity partial, needed to
    # flush remains in between partial renders.
    def single_content_for(name, content = nil, &block)
      @view_flow.set(name, ActiveSupport::SafeBuffer.new)
      content_for(name, content, &block)
    end

    private

    # Batch-loads polymorphic sources for real ActiveRecord activity lists.
    # Pass +preload_trackables: false+ to opt out. Non-ActiveRecord or mock
    # collections are ignored by the preloader.
    def preload_trackables(activities, options)
      flag = options.delete(:preload_trackables)
      return if flag == false

      PublicActivity::TrackablePreloader.preload(activities)
    end
  end
end

ActiveSupport.on_load(:action_view) do
  include PublicActivity::ViewHelpers
end
