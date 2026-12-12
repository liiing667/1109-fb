# frozen_string_literal: true

module PublicActivity
  # Provides logic for rendering activities. Handles both i18n strings
  # support and smart partials rendering (different templates per activity key).
  module Renderable
    # Options consumed by the renderer itself. They describe how an activity
    # is rendered and must not become part of the persisted historical data.
    RENDER_CONTROL_KEYS = %i[
      root layout_root layout display locals
      clear_display_params snapshot_only reset_display_params preload_trackables
    ].freeze

    # Common parameter keys used to store the name captured when an activity
    # was recorded. Applications can also pass an explicit key list to
    # {#historical_name}.
    SNAPSHOT_NAME_KEYS = %i[
      material_name approved_material_name material_title
      subject_name snapshot_name name title display_name
    ].freeze

    # Virtual attribute returning text description of the activity
    # using the activity's key to translate using i18n.
    def text(params = {})
      # TODO: some helper for key transformation for two supported formats
      k = key.split('.')
      k.unshift('activity') if k.first != 'activity'
      k = k.join('.')

      translate_params = historical_parameters.merge(render_data_params(params))
      I18n.t(k, **translate_params)
    end

    # Renders activity from views.
    #
    # @param [ActionView::Base] context
    # @return [nil] nil
    #
    # Renders activity to the given ActionView context with included
    # AV::Helpers::RenderingHelper (most commonly just ActionView::Base)
    #
    # The *preferred* *way* of rendering activities is
    # to provide a template specifying how the rendering should be happening.
    # However, one may choose using _I18n_ based approach when developing
    # an application that supports plenty of languages.
    #
    # If partial view exists that matches the *key* attribute
    # renders that partial with local variables set to contain both
    # Activity and activity_parameters (hash with indifferent access)
    #
    # Otherwise, it outputs the I18n translation to the context
    # @example Render a list of all activities from a view (erb)
    #   <ul>
    #     <% for activity in PublicActivity::Activity.all %>
    #      <li><%= render_activity(activity) %></li>
    #     <% end %>
    #   </ul>
    #
    # = Layouts
    # You can supply a layout that will be used for activity partials
    # with :layout param.
    # Keep in mind that layouts for partials are also partials.
    # @example Supply a layout
    #   # in views:
    #   #   All examples look for a layout in app/views/layouts/_activity.erb
    #    render_activity @activity, :layout => "activity"
    #    render_activity @activity, :layout => "layouts/activity"
    #    render_activity @activity, :layout => :activity
    #
    #   # app/views/layouts/_activity.erb
    #   <p><%= a.created_at %></p>
    #   <%= yield %>
    #
    # == Custom Layout Location
    # You can customize the layout directory by supplying :layout_root
    # or by using an absolute path.
    #
    # @example Declare custom layout location
    #
    #   # Both examples look for a layout in "app/views/custom/_layout.erb"
    #
    #    render_activity @activity, :layout_root => "custom"
    #    render_activity @activity, :layout      => "/custom/layout"
    #
    # = Creating a template
    # To use templates for formatting how the activity should render,
    # create a template based on activity key, for example:
    #
    # Given a key _activity.article.create_, create directory tree
    # _app/views/public_activity/article/_ and create the _create_ partial there
    #
    # Note that if a key consists of more than three parts splitted by commas, your
    # directory structure will have to be deeper, for example:
    #   activity.article.comments.destroy => app/views/public_activity/articles/comments/_destroy.html.erb
    #
    # == Custom Directory
    # You can override the default `public_directory` template root with the :root parameter
    #
    # @example Custom template root
    #    # look for templates inside of /app/views/custom instead of /app/views/public_directory
    #    render_activity @activity, :root => "custom"
    #
    # == Variables in templates
    # From within a template there are two variables at your disposal:
    # * activity (aliased as *a* for a shortcut)
    # * params   (aliased as *p*) [converted into a HashWithIndifferentAccess]
    #
    # @example Template for key: _activity.article.create_ (erb)
    #   <p>
    #     Article <strong><%= p[:name] %></strong>
    #     was written by <em><%= p["author"] %></em>
    #     <%= distance_of_time_in_words_to_now(a.created_at) %>
    #   </p>
    def render(context, options = {})
      # Never mutate the options hash supplied by the caller or by a batch
      # helper. A fresh hash also prevents one render's controls from becoming
      # the defaults for a later render of the same activity object.
      render_options = options.is_a?(Hash) ? options.dup : {}
      clear_display_params = extract_clear_display_option!(render_options)

      partial_root  = render_options.delete(:root) || 'public_activity'
      partial_path  = nil
      layout_root   = render_options.delete(:layout_root) || 'layouts'

      if render_options.has_key?(:display)
        if render_options[:display].to_sym == :"i18n"
          text = self.text(render_data_params(render_options, clear: clear_display_params))
          return context.render :text => text, :plain => text
        else
          partial_path = File.join(partial_root, render_options[:display].to_s)
        end
      end

      context.render(
        render_options.merge({
          :partial => prepare_partial(partial_root, partial_path),
          :layout  => prepare_layout(layout_root, render_options.delete(:layout)),
          :locals  => prepare_locals(
            render_options,
            render_options.delete(:locals),
            clear_display_params: clear_display_params
          )
        })
      )
    end

    def prepare_partial(root, path)
      path || self.template_path(self.key, root)
    end

    def prepare_locals(params, explicit_locals = nil, clear_display_params: false)
      locals = explicit_locals || params.delete(:locals) || Hash.new

      controller  = PublicActivity.get_controller
      prepared_params = prepare_parameters(
        params,
        clear_display_params: clear_display_params
      )
      locals.merge(
        {
          :a              => self,
          :activity       => self,
          :controller     => controller,
          :current_user   => controller.respond_to?(:current_user) ? controller.current_user : nil,
          :p              => prepared_params,
          :params         => prepared_params
        }
      )
    end

    def prepare_layout(root, layout)
      if layout
        path = layout.to_s
        unless path.start_with?(root) || path.start_with?("/")
          return File.join(root, path)
        end
      end
      layout
    end

    # Builds the view parameter hash for one render. The stored activity
    # parameters are always the historical base; render-time options are only
    # a view projection and are never written back to the activity.
    def prepare_parameters(params, clear_display_params: false)
      overrides = clear_display_params ? {} : render_data_params(params)
      historical_parameters.merge(overrides)
    end

    # Persisted activity parameters as an indifferent hash.
    def historical_parameters
      raw_parameters = parameters
      raw_parameters.is_a?(Hash) ? raw_parameters.with_indifferent_access : {}.with_indifferent_access
    end

    # Reads a value from the immutable activity snapshot. Symbol and string
    # keys are both accepted.
    def snapshot_value(*keys)
      snapshot = historical_parameters
      normalize_snapshot_keys(keys).each do |key|
        value = snapshot[key]
        return value if present_snapshot_value?(value)
      end
      nil
    end

    # Resolves the name that should represent this historical activity.
    #
    # The approved name is read from the activity's own snapshot first.
    # Legacy activities created before the snapshot was recorded fall back to
    # the current source attribute when the source still exists. If the source
    # has been removed, +fallback+ is returned (nil by default).
    def historical_name(*keys, fallback: nil)
      key_list = keys.flatten.compact
      key_list = SNAPSHOT_NAME_KEYS if key_list.empty?

      snapshot_name = snapshot_value(*key_list)
      return snapshot_name if present_snapshot_value?(snapshot_name)

      source = historical_trackable
      if source
        %i[material_name approved_material_name name title display_name].each do |attribute|
          next unless source.respond_to?(attribute)

          current_value = source.public_send(attribute)
          return current_value if present_snapshot_value?(current_value)
        end
      end

      fallback
    end
    alias_method :snapshot_name, :historical_name

    # Returns the batch-preloaded source when available, otherwise the normal
    # polymorphic association. A missing source is represented by nil rather
    # than raising while rendering history.
    def historical_trackable
      if instance_variable_defined?(:@public_activity_preloaded_trackable)
        return @public_activity_preloaded_trackable
      end

      trackable
    rescue StandardError
      nil
    end

    # Whether neither a snapshot name nor a currently available source can
    # provide a display name.
    def trackable_missing?
      historical_trackable.nil?
    end

    private

    def extract_clear_display_option!(options)
      clear = options.delete(:clear_display_params) ||
              options.delete(:snapshot_only) ||
              options.delete(:reset_display_params)
      !!clear
    end

    # Removes renderer control keys before treating remaining options as
    # template data. A duplicated hash is used so the caller's options are
    # unaffected.
    def render_data_params(params, clear: false)
      return {} if clear || !params.is_a?(Hash)

      data = params.dup
      RENDER_CONTROL_KEYS.each { |key| data.delete(key) }
      data
    end

    def normalize_snapshot_keys(keys)
      keys.flatten.compact.map do |key|
        key.respond_to?(:to_sym) ? key.to_sym : key
      end.uniq
    end

    def present_snapshot_value?(value)
      return false if value.nil?
      return true unless value.respond_to?(:blank?)

      !value.blank?
    end

    protected

    # Builds the path to template based on activity key
    def template_path(key, partial_root)
      path = key.split(".")
      path.delete_at(0) if path[0] == "activity"
      path.unshift partial_root
      path.join("/")
    end
  end
end
