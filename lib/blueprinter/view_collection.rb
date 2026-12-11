# frozen_string_literal: true

require 'blueprinter/view'

module Blueprinter
  # @api private
  #
  # ViewCollection manages the views defined in a Blueprint, along with their fields and transformers.
  #
  # To improve performance, the "structure" of each view is cached. Once the first view is accessed, we prewarm the
  # cache for _all_ views (while this isn't the _most_ optimal approach, the overhead is negligible, and allows the
  # caching logic to be quite simple).
  #
  # Inheritance is tracked as a live parent/child chain instead of a one-time copy. When a view is compiled it walks
  # the chain, so fields, exclusions, included views, and transformers added to a parent after a subclass was defined
  # still reach the subclass. A view's own declarations always take precedence over the same-named declarations it
  # inherited, so an explicit override or exclusion in a subclass is never undone by a parent recompile.
  #
  # Thread Safety: view data is lazily compiled into a frozen snapshot on first access, and is published atomically.
  # A mutex serializes the compilation itself to prevent duplicate work. After compilation, reads bypass the mutex
  # entirely. Mutation never mutates a published snapshot: it bumps an integer generation and atomically replaces the
  # snapshot with a freshly compiled one, so every render keeps using one complete, internally consistent declaration.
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
      @cache = nil
      @generation = 0
      @parent = nil
      @children = []
    end

    # Dynamically inherit another collection. Rather than copying the parent's views, the parent is linked so that
    # every compilation sees the parent's current declarations. Rebuild work is confined to this collection and its
    # descendants; unrelated collections keep their cached snapshot.
    def inherit(view_collection)
      @parent = view_collection
      view_collection.send(:register_child, self)
      invalidate_cache!
    end

    # Monotonic counter bumped on every structural mutation. Read without the lock, it lets memos (such as the
    # Reflection caches) detect staleness safely on every Ruby engine without a boolean "finalized" flag.
    attr_reader :generation

    # Replaces the compiled field/transformer snapshot with one reflecting the current declarations. The published
    # snapshot is always a complete, frozen object; it is swapped by a single reference assignment, so a render that
    # started before the mutation finishes with one coherent declaration instead of a mix of two versions.
    def invalidate_cache!
      rebuild_with_ancestors!
      invalidate_descendants!
    end

    # @param [String] view_name
    # @return [Boolean] true if the view exists, false otherwise
    def view?(view_name)
      effective_view_names.include?(view_name)
    end

    # View names declared by this collection or any collection it inherits from.
    # @return [Array<Symbol>]
    def effective_view_names
      chain.flat_map { |collection| collection.views.keys }.uniq
    end

    # Returns an array of Field objects for the provided View.
    # @param [String] view_name
    # @return [Array<Field>]
    def fields_for(view_name)
      current_snapshot[:fields][view_name]
    end

    # Returns an array of Transformer objects for the provided View.
    # @param [String] view_name
    # @return [Array<Transformer>]
    def transformers(view_name)
      current_snapshot[:transformers][view_name]
    end

    # Returns the currently published, fully frozen snapshot ({ fields:, transformers: }). Render code captures the
    # returned reference once so a concurrent definition swap cannot mix two declarations inside a single response.
    # @return [Hash]
    def current_snapshot
      snapshot = @cache
      return snapshot if snapshot

      @cache_mutex.synchronize do
        rebuild_locked! unless @cache
        @cache
      end
    end

    # @param [String] view_name
    # @return [View]
    def [](view_name)
      return @views[view_name] if @views.key?(view_name)

      created = false
      @cache_mutex.synchronize do
        unless @views.key?(view_name)
          @views[view_name] = View.new(view_name)
          created = true
          bump_generation!
          rebuild_locked!
        end
        @views[view_name]
      end
      # Keep the inheritance chain consistent and propagate the newly available view without holding this lock.
      invalidate_descendants! if created
    end

    private

    attr_reader :parent, :children

    def register_child(child)
      @cache_mutex.synchronize do
        children << child unless children.include?(child)
      end
    end

    def bump_generation!
      @generation += 1
    end

    # Rebuilds this collection (bumping its generation) and every collection it inherits from. The chain is rebuilt
    # root-first so each descendant compiles against an up-to-date parent snapshot.
    def rebuild_with_ancestors!
      parent&.send(:rebuild_ancestors!)

      @cache_mutex.synchronize do
        bump_generation!
        rebuild_locked!
      end
    end

    # Rebuilds the snapshot along the inheritance chain root-first, without bumping generations: callers that only
    # need the chain recompiled (e.g. a view appearing in a sibling collection) must not advance unrelated memos.
    def rebuild_ancestors!
      parent&.send(:rebuild_ancestors!)

      @cache_mutex.synchronize { rebuild_locked! }
    end

    # Descendants compile against this collection, so their snapshots must reflect the new declarations too.
    def invalidate_descendants!
      children.each { |child| child.invalidate_cache! }
    end

    def rebuild_locked!
      @cache = build_cache
    end

    def chain
      ancestors + [self]
    end

    def ancestors
      parent ? parent.send(:chain) : []
    end

    def effective_view(view_name)
      collection = collection_owning(view_name)
      collection&.views&.fetch(view_name, nil)
    end

    def collection_owning(view_name)
      chain.find { |collection| collection.views.key?(view_name) }
    end

    def identifier_fields
      # Merge each collection's own identifier view root-to-leaf so a subclass can replace an inherited identifier.
      fields = {}
      chain.each do |collection|
        fields.merge!(collection.views[:identifier].fields)
      end
      fields.values
    end

    def build_cache
      fields = {}
      transformers = {}

      effective_view_names.each do |view_name|
        fields[view_name] = build_fields_for(view_name).freeze
        transformers[view_name] = build_transformers(view_name).freeze
      end

      { fields: fields.freeze, transformers: transformers.freeze }.freeze
    end

    def build_fields_for(view_name)
      return identifier_fields if view_name == :identifier

      fields, excluded_fields = sortable_fields_chain(view_name)
      sorted_fields = sort_by_definition ? sort_by_def(view_name, fields) : fields.values.sort_by(&:name)

      (identifier_fields + sorted_fields).tap do |fields_array|
        fields_array.reject! { |field| excluded_fields.include?(field.name) }
      end
    end

    def build_transformers(view_name)
      all_transformers = chain.flat_map do |collection|
        next [] unless collection.views.key?(view_name)

        included_transformers = collection.send(:gather_transformers_from_included_views, view_name).reverse
        [*collection.views[:default].view_transformers, *included_transformers]
      end.uniq

      all_transformers.empty? ? Blueprinter.configuration.default_transformers : all_transformers
    end

    # Walks the inheritance chain root-to-leaf, layering each collection's own contribution. A field or exclusion
    # declared by a descendant replaces the same-named contribution inherited from an ancestor.
    def sortable_fields_chain(view_name)
      fields = {}
      excluded_fields = {}

      chain.each do |collection|
        next unless collection.views.key?(view_name)

        view_fields, view_excluded_fields = collection.send(:sortable_fields, view_name)
        fields.merge!(view_fields)
        excluded_fields.merge!(view_excluded_fields)
      end

      [fields, excluded_fields]
    end

    # @param [String] view_name
    # @return [Array<(Hash, Hash<String, NilClass>)>] fields, excluded_fields
    def sortable_fields(view_name)
      excluded_fields = {}
      fields = views[:default].fields.clone
      views[view_name].included_view_names.each do |included_view_name|
        next if view_name == included_view_name

        owning_collection = collection_owning(included_view_name)
        next unless owning_collection

        view_fields, view_excluded_fields = owning_collection.send(:sortable_fields, included_view_name)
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
      chain.each do |collection|
        next unless collection.views.key?(:default)

        collection.views[:default].definition_order.each do |definition|
          add_to_ordered_fields(ordered_fields, definition, fields, view_name)
        end
      end
      ordered_fields.values
    end

    # view_name_filter allows to follow definition order all the way down starting from the view_name given to sort_by_def()
    # but include no others at the top-level
    def add_to_ordered_fields(ordered_fields, definition, fields, view_name_filter = nil)
      if definition.view?
        if view_name_filter.nil? || view_name_filter == definition.name
          defined_view = effective_view(definition.name)
          if defined_view
            defined_view.definition_order.each do |defined|
              add_to_ordered_fields(ordered_fields, defined, fields)
            end
          end
        end
      else
        ordered_fields[definition.name] = fields[definition.name]
      end
    end

    def gather_transformers_from_included_views(view_name)
      current_view = views[view_name]
      return [] unless current_view

      already_included_transformers = current_view.included_view_names.flat_map do |included_view_name|
        next [] if view_name == included_view_name

        owning_collection = collection_owning(included_view_name)
        next [] unless owning_collection

        owning_collection.send(:gather_transformers_from_included_views, included_view_name)
      end
      [*already_included_transformers, *current_view.view_transformers].uniq
    end
  end
end
