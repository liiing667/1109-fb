# frozen_string_literal: true

module ActiveType
  # Stable, de-duplicated pagination for a relation with one-to-many joins.
  #
  # A plain `LIMIT/OFFSET` page is applied before Active Record collapses
  # join rows. If one base record matches several association rows, the page
  # can contain duplicate base records and a distinct base record near the
  # page boundary can be displaced.
  #
  # `RelationPage` first evaluates the filtered and ordered base primary keys
  # in a grouped query, applies the page limits to that key query, and then
  # loads the full records through the cast relation's model. The page query
  # therefore returns at most `per_page` base rows from the database instead
  # of loading the complete joined result into the application.
  class RelationPage
    attr_reader :relation, :page, :per_page, :ids, :records, :total_count

    def self.call(relation, page:, per_page:)
      new(relation, page: page, per_page: per_page).call
    end

    def initialize(relation, page:, per_page:)
      @relation = relation
      @page = normalize_page(page)
      @per_page = normalize_per_page(per_page)
      @ids = []
      @records = []
      @total_count = 0
    end

    def call
      id_relation = build_id_relation
      @ids = id_relation.limit(@per_page).offset(offset).to_a.map(&:id)
      @records = load_records
      @total_count = relation.unscope(:limit, :offset).distinct.count(primary_key)
      self
    end

    def total_pages
      return 0 if total_count.zero?
      (total_count + per_page - 1) / per_page
    end

    def empty?
      records.empty?
    end

    private

    def normalize_page(value)
      page = value.to_i
      page < 1 ? 1 : page
    end

    def normalize_per_page(value)
      per_page = value.to_i
      raise ArgumentError, 'per_page must be a positive integer' if per_page <= 0
      per_page
    end

    def offset
      (page - 1) * per_page
    end

    def model
      relation.klass
    end

    def primary_key
      model.primary_key
    end

    def qualified_primary_key
      "#{model.table_name}.#{primary_key}"
    end

    def build_id_relation
      id_relation = relation.unscope(:limit, :offset)
      id_relation = id_relation.select(qualified_primary_key)
      id_relation = id_relation.group(qualified_primary_key)

      # Add a unique final tie-breaker so equal sort values and join
      # multiplicities cannot make page boundaries move between requests.
      id_relation.order(Arel.sql("#{qualified_primary_key} ASC"))
    end

    def load_records
      return [] if ids.empty?

      records = model.where(primary_key => ids).to_a
      records_by_id = records.index_by(&:id)
      ids.map { |id| records_by_id[id] }.compact
    end
  end
end
