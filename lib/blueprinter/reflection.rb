# frozen_string_literal: true

module Blueprinter
  #
  # Public methods for reflecting on a Blueprint.
  #
  module Reflection
    Field = Struct.new(:name, :display_name, :options)
    Association = Struct.new(:name, :display_name, :blueprint, :view, :options)

    #
    # Returns a Hash of views keyed by name.
    #
    # Example:
    #
    #   widget_view = WidgetBlueprint.reflections[:default]
    #   category = widget_view.associations[:category]
    #   category.blueprint
    #   => CategoryBlueprint
    #   category.view
    #   => :default
    #
    # @return [Hash<Symbol, Blueprinter::Reflection::View>]
    #
    def reflections
      return @_reflections if defined?(@_reflections) && @_reflections_generation == view_collection.generation

      @_reflections = view_collection.effective_view_names.each_with_object({}) do |view_name, views|
        views[view_name] = View.new(view_name, view_collection)
      end
      @_reflections_generation = view_collection.generation

      @_reflections
    end

    #
    # Represents a view within a Blueprint.
    #
    class View
      attr_reader :name

      def initialize(name, view_collection)
        @name = name
        @view_collection = view_collection
      end

      #
      # Returns a Hash of fields in this view (recursive) keyed by method name.
      #
      # @return [Hash<Symbol, Blueprinter::Reflection::Field>]
      #
      def fields
        refresh! unless @_fields_generation == @view_collection.generation

        @_fields
      end

      #
      # @return [Hash<Symbol, Blueprinter::Reflection::Association>]
      #
      def associations
        refresh! unless @_associations_generation == @view_collection.generation

        @_associations
      end

      private

      # Rebuilds both memos from the current compiled snapshot, keeping reflection in lockstep with what renders
      # actually emit. The generation check (an integer read, not a boolean flag) works without synchronization on
      # every Ruby engine; a stale memo is simply replaced rather than mutated in place.
      def refresh!
        fields = {}
        associations = {}

        @view_collection.fields_for(name).each do |field|
          if field.options[:association]
            blueprint = field.options.fetch(:blueprint)
            view = field.options[:view] || :default
            associations[field.name] = Association.new(field.method, field.name, blueprint, view, field.options)
          else
            fields[field.name] = Field.new(field.method, field.name, field.options)
          end
        end

        @_fields = fields
        @_associations = associations
        @_fields_generation = @view_collection.generation
        @_associations_generation = @view_collection.generation
      end
    end
  end
end
