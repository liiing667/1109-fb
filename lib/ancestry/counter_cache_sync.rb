# frozen_string_literal: true

module Ancestry
  # Reconcile one or more direct-child counter columns from the real ancestry
  # relation.
  #
  # The legacy `counter_cache:` option keeps one count with incremental
  # `increment_counter` / `decrement_counter` calls.  This helper is intended for
  # columns whose value has an additional predicate (for example the number of
  # public photos in a section).  A saved record can affect at most its old and
  # new parent directories, so reconciliation reads and writes only those
  # parent rows.
  module CounterCacheSync
    extend self

    class Definition
      attr_reader :column, :predicate

      def initialize(column, predicate = true)
        @column = column.to_s
        @predicate = predicate
      end

      def predicate_scope(scope)
        case predicate
        when true, nil
          scope
        when Hash
          scope.where(predicate)
        when String
          scope.where(predicate)
        when Proc
          scope.instance_exec(scope, &predicate)
        when ActiveRecord::Relation
          predicate
        else
          raise Ancestry::AncestryException,
                I18n.t("ancestry.invalid_counter_predicate", :column => column)
        end
      end
    end

    def normalize(definitions)
      raw_definitions =
        case definitions
        when nil, true, false
          []
        when Hash
          if definitions.key?(:column) || definitions.key?("column")
            [definitions]
          else
            definitions.map { |column, predicate| { :column => column, :predicate => predicate } }
          end
        when Array
          definitions.map { |definition| definition.is_a?(Hash) ? definition : { :column => definition } }
        else
          raise Ancestry::AncestryException, I18n.t("ancestry.invalid_counter_cache_definitions")
        end

      raw_definitions.map do |definition|
        column = definition[:column] || definition["column"]
        predicate =
          if definition.key?(:scope) || definition.key?("scope")
            definition[:scope] || definition["scope"]
          elsif definition.key?(:where) || definition.key?("where")
            definition[:where] || definition["where"]
          elsif definition.key?(:condition) || definition.key?("condition")
            definition[:condition] || definition["condition"]
          elsif definition.key?(:predicate) || definition.key?("predicate")
            definition[:predicate] || definition["predicate"]
          else
            true
          end

        Definition.new(column, predicate)
      end
    end

    def capture_destroy_context(record)
      return if record.ancestry_callbacks_disabled?

      klass = record.class.ancestry_base_class
      config = klass.ancestry_counter_cache_config
      return unless config

      raw_ancestry = klass.unscoped.where(config[:primary_key] => record.id)
                          .pick(config[:ancestry_column])
      parent_id = parse_parent_id(config, raw_ancestry)
      record.instance_variable_set(:@ancestry_counter_destroy_parent_id, parent_id)
    end

    def sync_record(record)
      return if record.ancestry_callbacks_disabled?

      klass = record.class.ancestry_base_class
      config = klass.ancestry_counter_cache_config
      return unless config

      parent_ids = affected_parent_ids(record, config)
      reconcile(klass, config, parent_ids)
    end

    def rebuild_all(klass, config)
      parent_ids = klass.unscoped.pluck(config[:primary_key])
      reconcile(klass, config, parent_ids)
    end

    def reconcile(klass, config, parent_ids)
      ids = normalize_parent_ids(config, parent_ids)
      return 0 if ids.empty?

      reconciled = 0
      ids.each_slice(1000) do |batch|
        reconciled += reconcile_batch(klass, config, batch)
      end
      reconciled
    end

    def live_count(parent, column)
      klass = parent.class.ancestry_base_class
      config = klass.ancestry_counter_cache_config
      definition = config && config[:definitions].find { |candidate| candidate.column == column.to_s }
      raise Ancestry::AncestryException, I18n.t("ancestry.unknown_counter_cache_column", :column => column) unless definition

      scope = definition.predicate_scope(klass.unscoped)
      scope.where(config[:ancestry_column] => parent.child_ancestry).count
    end

    private

    def affected_parent_ids(record, config)
      ids = []
      ids << parse_parent_id(config, record.read_attribute(config[:ancestry_column])) if record.persisted?

      if record.respond_to?(:parent_id_before_last_save)
        previous = record.parent_id_before_last_save
        ids << previous
      end

      captured = record.instance_variable_get(:@ancestry_counter_destroy_parent_id)
      ids << captured if captured
      ids.compact.uniq
    end

    def parse_parent_id(config, raw_ancestry)
      return nil if raw_ancestry.nil?

      parsed = if config[:integer_pk]
        config[:format_module].parse_integer(raw_ancestry)
      else
        config[:format_module].parse(raw_ancestry)
      end
      parsed.last
    rescue ArgumentError, TypeError
      nil
    end

    def normalize_parent_ids(config, parent_ids)
      Array(parent_ids).compact.uniq.map do |parent_id|
        if config[:integer_pk] && parent_id.respond_to?(:to_i)
          parent_id.to_i
        else
          parent_id
        end
      end
    end

    def reconcile_batch(klass, config, parent_ids)
      parents = klass.unscoped.where(config[:primary_key] => parent_ids)
                     .select(config[:primary_key], config[:ancestry_column])
                     .to_a
      return 0 if parents.empty?

      child_ancestry_by_parent = {}
      parents.each do |parent|
        parent_id = parent[config[:primary_key]]
        child_ancestry_by_parent[parent_id] =
          config[:format_module].child_ancestry_value(parent[config[:ancestry_column]], parent_id)
      end
      child_ancestries = child_ancestry_by_parent.values

      counts_by_column = {}
      config[:definitions].each do |definition|
        relation = definition.predicate_scope(klass.unscoped)
        grouped_counts = relation.where(config[:ancestry_column] => child_ancestries).group(config[:ancestry_column]).count
        counts_by_column[definition.column] = child_ancestry_by_parent.transform_values do |child_ancestry|
          grouped_counts[child_ancestry] || 0
        end
      end

      update_counters!(klass, config, parent_ids, counts_by_column)
      parents.size
    end

    def update_counters!(klass, config, parent_ids, counts_by_column)
      connection = klass.connection
      primary_key = connection.quote_column_name(config[:primary_key])
      table_name = connection.quote_table_name(klass.table_name)
      quoted_ids = parent_ids.map { |parent_id| connection.quote(parent_id) }.join(", ")

      set_clauses = config[:definitions].map do |definition|
        column = connection.quote_column_name(definition.column)
        cases = counts_by_column.fetch(definition.column).map do |parent_id, count|
          "WHEN #{connection.quote(parent_id)} THEN #{count.to_i}"
        end.join(" ")
        "#{column} = CASE #{primary_key} #{cases} ELSE #{column} END"
      end.join(", ")

      sql = +"UPDATE #{table_name} SET #{set_clauses} WHERE #{primary_key} IN (#{quoted_ids})"
      connection.update(sql, "Ancestry counter cache reconciliation")
    end
  end
end
