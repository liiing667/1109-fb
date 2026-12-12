# frozen_string_literal: true

module PublicActivity
  # Batch-loads polymorphic trackable sources for a page or batch of
  # activities.
  #
  # Polymorphic associations cannot be handled by one ordinary
  # +includes(:trackable)+ query. This loader groups activities by
  # +trackable_type+, loads each source class once for all ids in the current
  # list, and caches the source on each activity. Activities that refer to the
  # same source therefore do not trigger one query per activity or repeated
  # lookups for the same source.
  #
  # The caller should pass the already paginated list/relation. The loader only
  # grows its query set with the records present on that page.
  module TrackablePreloader
    module_function

    # Preloads trackable sources for +activities+ and returns the same list.
    def preload(activities)
      list = normalize_activities(activities)
      return list unless active_record_activities?(list)

      list.group_by { |activity| activity.trackable_type.to_s }.each do |type, group|
        next if type.empty?

        source_class = resolve_source_class(type, group)
        next unless source_class

        ids = group.map(&:trackable_id).compact.uniq
        sources = index_sources(source_class, ids)

        group.each do |activity|
          source = sources[activity.trackable_id] ||
                   sources[activity.trackable_id.to_s]
          cache_source(activity, source)
        end
      end

      list
    end

    def normalize_activities(activities)
      return [activities] if active_record_activity?(activities)
      return activities.to_a if collection_like?(activities)

      activities
    end

    def collection_like?(activities)
      activities.class.respond_to?(:ancestors) &&
        activities.class.ancestors.include?(Enumerable)
    end

    def active_record_activity?(activity)
      defined?(ActiveRecord::Base) &&
        activity.class.respond_to?(:ancestors) &&
        activity.class.ancestors.include?(ActiveRecord::Base)
    end

    def active_record_activities?(list)
      defined?(ActiveRecord::Base) &&
        !list.empty? &&
        list.all? do |activity|
          active_record_activity?(activity)
        end
    end

    def resolve_source_class(type, group)
      type.constantize
    rescue NameError
      # Test helpers and dynamically declared models may override #name without
      # defining a matching top-level constant.
      ActiveRecord::Base.descendants.find { |klass| klass.name == type } ||
        group.first&.trackable&.class
    rescue StandardError
      nil
    end

    def index_sources(source_class, ids)
      return {} if ids.empty?

      primary_key = source_class.primary_key
      source_class.where(primary_key => ids).index_by do |record|
        record.public_send(primary_key)
      end
    rescue StandardError
      {}
    end

    def cache_source(activity, source)
      # Read by Renderable#historical_trackable even when an ORM association
      # cache API is unavailable or behaves differently across Rails versions.
      activity.instance_variable_set(:@public_activity_preloaded_trackable, source)

      return unless activity.respond_to?(:association)

      association = activity.association(:trackable)
      association.target = source
    rescue StandardError
      # Snapshot-based rendering must continue even if association caching
      # fails; the explicit snapshot remains the historical source of truth.
    end
  end
end
