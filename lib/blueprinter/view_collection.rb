# frozen_string_literal: true

require 'blueprinter/view'
require 'blueprinter/errors/circular_include'

module Blueprinter
  # @api private
  #
  # ViewCollection manages the views defined in a Blueprint, along with their fields and transformers.
  #
  # To improve performance, the "structure" of each view is cached. Each view is compiled independently on first
  # access, so a malformed view (for example one whose +include_view+ chain forms a cycle) only fails its own
  # compilations; unrelated views in the same Blueprint keep rendering normally.
  #
  # Thread Safety: view data is lazily compiled into a frozen snapshot on first access, and is assigned atomically. A
  # mutex serializes the compilation itself to prevent duplicate work. After compilation, reads bypass the mutex entirely.
  #
  # Future optimization: a public compile! method could allow eager compilation at boot time
  # (e.g. in a Rails after_initialize hook) to move the first-render compilation cost (~10µs per
  # blueprint) out of the request path entirely.
  class ViewCollection
    attr_reader :views, :sort_by_definition

    def initialize
      @views = {
        identifier: View.new(:identifier),
        default: View.new(:default)
      }
      @sort_by_definition = Blueprinter.configuration.sort_fields_by.eql?(:definition)
      @cache_mutex = Mutex.new
      @fields_cache = {}
      @transformers_cache = {}
      @include_order_cache = {}
      @sortable_fields_cache = {}
    end

    def inherit(view_collection)
      view_collection.views.each do |view_name, view|
        self[view_name].inherit(view)
      end

      invalidate_cache!
    end

    # Clears the compiled field/transformer cache. This should be called after any mutation to a view's fields,
    # exclusions, or transformers to ensure the cache reflects the current state.
    def invalidate_cache!
      @cache_mutex.synchronize do
        @fields_cache.clear
        @transformers_cache.clear
        @include_order_cache.clear
        @sortable_fields_cache.clear
      end
    end

    # @param [String] view_name
    # @return [Boolean] true if the view exists, false otherwise
    def view?(view_name)
      views.key? view_name
    end

    # Returns an array of Field objects for the provided View.
    # @param [String] view_name
    # @return [Array<Field>]
    def fields_for(view_name)
      @fields_cache[view_name] || compile_fields_for(view_name)
    end

    # Returns an array of Transformer objects for the provided View.
    # @param [String] view_name
    # @return [Array<Transformer>]
    def transformers(view_name)
      @transformers_cache[view_name] || compile_transformers_for(view_name)
    end

    # @param [String] view_name
    # @return [View]
    def [](view_name)
      return @views[view_name] if @views.key?(view_name)

      @cache_mutex.synchronize do
        unless @views.key?(view_name)
          @views[view_name] = View.new(view_name)
          invalidate_cache!
        end
        @views[view_name]
      end
    end

    private

    def identifier_fields
      views[:identifier].fields.values
    end

    def compile_fields_for(view_name)
      @cache_mutex.synchronize do
        # Re-check after acquiring the lock; another thread may have compiled this view first.
        @fields_cache[view_name] || begin
          fields = build_fields_for(view_name).freeze
          @fields_cache[view_name] = fields
        end
      end
    end

    def compile_transformers_for(view_name)
      @cache_mutex.synchronize do
        # Re-check after acquiring the lock; another thread may have compiled this view first.
        @transformers_cache[view_name] || begin
          transformers = build_transformers(view_name).freeze
          @transformers_cache[view_name] = transformers
        end
      end
    end

    def build_fields_for(view_name)
      return identifier_fields if view_name == :identifier

      fields, excluded_fields = sortable_fields(view_name)
      sorted_fields = sort_by_definition ? sort_by_def(view_name, fields) : fields.values.sort_by(&:name)

      (identifier_fields + sorted_fields).tap do |fields_array|
        fields_array.reject! { |field| excluded_fields.include?(field.name) }
      end
    end

    # @param [String] view_name
    # @return [Array<(Hash, Hash<String, NilClass>)>] fields, excluded_fields
    def sortable_fields(view_name)
      cached = @sortable_fields_cache[view_name]
      # Hand out copies: callers merge! into the field hash, and each compiled snapshot must own its structures.
      return [cached[0].clone, cached[1].clone] if cached

      @sortable_fields_cache[view_name] = build_sortable_fields(view_name)
      sortable_fields(view_name)
    end

    def build_sortable_fields(view_name)
      excluded_fields = {}
      fields = views[:default].fields.clone
      included_views_postorder(view_name).each do |included_view_name|
        view_fields, view_excluded_fields = sortable_fields(included_view_name)
        fields.merge!(view_fields)
        excluded_fields.merge!(view_excluded_fields)
      end
      fields.merge!(views[view_name].fields) unless view_name == :default

      views[view_name].excluded_field_names.each { |name| excluded_fields[name] = nil }

      [fields, excluded_fields]
    end

    # select and order members of fields according to traversal of the definition_orders
    def sort_by_def(view_name, fields)
      ordered_fields = {}
      views[:default].definition_order.each do |definition|
        add_to_ordered_fields(ordered_fields, definition, fields, view_name)
      end
      ordered_fields.values
    end

    # view_name_filter allows to follow definition order all the way down starting from the view_name given to sort_by_def()
    # but include no others at the top-level
    def add_to_ordered_fields(ordered_fields, definition, fields, view_name_filter = nil)
      if definition.view?
        if view_name_filter.nil? || view_name_filter == definition.name
          views[definition.name].definition_order.each do |defined|
            add_to_ordered_fields(ordered_fields, defined, fields)
          end
        end
      else
        ordered_fields[definition.name] = fields[definition.name]
      end
    end

    # Depth-first, post-order traversal of the views reached through +include_view+, following the include
    # declarations in order. Each view appears at most once even when it is shared across many branches, so a wide
    # acyclic inclusion graph is never re-expanded once per path. Raises Errors::CircularInclude with the full chain
    # when the graph contains a cycle.
    # Called while +@cache_mutex+ is held, so it memoizes into +@include_order_cache+ without taking the lock again
    # (a Ruby +Mutex+ is not reentrant).
    def included_views_postorder(root_view_name)
      @include_order_cache[root_view_name] || begin
        ordered = traverse_included_views(root_view_name)
        # The root view is the post-order anchor, not one of its own includes.
        @include_order_cache[root_view_name] = ordered[0...-1].freeze
      end
    end

    def traverse_included_views(root_view_name)
      ordered = []
      finished = {}
      stack = [[root_view_name, 0]]

      until stack.empty?
        view_name, edge_index = stack.last
        included_name = views[view_name].included_view_names[edge_index]
        next if advance_traversal(stack, ordered, finished, view_name, included_name)
      end

      ordered
    end

    # Advances one DFS edge. Returns true when the edge was consumed (node finished or an already
    # finished include), false when a new include view was pushed onto the stack.
    def advance_traversal(stack, ordered, finished, view_name, included_name)
      if included_name.nil?
        finished[view_name] = true
        ordered << view_name
        stack.pop
      elsif stack.any? { |name, _index| name == included_name }
        cycle_start = stack.index { |name, _index| name == included_name }
        raise Errors::CircularInclude, (stack[cycle_start..].map(&:first) << included_name)
      elsif finished[included_name]
        stack.last[1] += 1
      else
        stack << [included_name, 0]
        return false
      end
      true
    end

    def gather_transformers_from_included_views(view_name)
      # Post-order include traversal, including the anchor view itself: the anchor's own transformers come
      # last, mirroring the previous recursive "includes first, then current view" expansion.
      [*included_views_postorder(view_name), view_name].flat_map do |included_view_name|
        views[included_view_name].view_transformers
      end.uniq
    end

    def build_transformers(view_name)
      included_transformers = gather_transformers_from_included_views(view_name).reverse
      all_transformers = [*views[:default].view_transformers, *included_transformers].uniq
      all_transformers.empty? ? Blueprinter.configuration.default_transformers : all_transformers
    end
  end
end
