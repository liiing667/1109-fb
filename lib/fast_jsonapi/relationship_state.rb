# frozen_string_literal: true

module FastJsonapi
  # Explicit loading state for a relationship.
  #
  # Plain `[]` is enough when the backend has confirmed that a relationship is
  # empty. It cannot represent a relationship that has not been queried yet or a
  # collection whose items are only partially ready. Return a
  # {RelationshipState} from a relationship block/object method to preserve
  # that distinction without inventing missing records.
  class RelationshipState
    include Enumerable

    UNKNOWN = :unknown
    EMPTY = :empty
    LOADED = :loaded
    PARTIAL = :partial
    STATES = [UNKNOWN, EMPTY, LOADED, PARTIAL].freeze

    attr_reader :state, :records, :pending_ids, :metadata

    def initialize(state, records = [], pending_ids: [], metadata: {})
      normalized_state = state.to_sym
      raise ArgumentError, "Unknown relationship state: #{state}" unless STATES.include?(normalized_state)

      @state = normalized_state
      @records = Array(records)
      @pending_ids = Array(pending_ids)
      @metadata = metadata.to_h
    end

    def self.unknown(**metadata)
      new(UNKNOWN, [], metadata: metadata)
    end

    def self.empty(**metadata)
      new(EMPTY, [], metadata: metadata)
    end

    def self.loaded(records, **metadata)
      new(LOADED, records, metadata: metadata)
    end

    def self.partial(records, pending_ids = [], **metadata)
      new(PARTIAL, records, pending_ids: pending_ids, metadata: metadata)
    end

    def explicit?
      true
    end

    def to_a
      records
    end
    alias to_ary to_a

    def each(&block)
      return enum_for(:each) unless block_given?

      records.each(&block)
    end

    def map(&block)
      records.map(&block)
    end

    def size
      records.size
    end
    alias length size

    def empty?
      records.empty?
    end

    def state_meta
      result = { load_state: state }

      case state
      when LOADED
        result[:count] = records.size
      when PARTIAL
        result[:ready_count] = records.size
        result[:pending_count] = pending_ids.size
        result[:pending_ids] = pending_ids
      end

      result.merge!(metadata)
      result
    end

    # Wraps an object that advertises its relationship load state through
    # `#fast_jsonapi_relationship_state`. Plain arrays and other values are
    # returned unchanged so existing relationship behavior is preserved.
    def self.coerce(value)
      return value if value.is_a?(RelationshipState)
      return nil unless value.respond_to?(:fast_jsonapi_relationship_state)

      advertised = value.fast_jsonapi_relationship_state
      return nil if advertised.nil?

      if advertised.is_a?(Hash)
        state = advertised[:state] || advertised['state']
        pending_ids = advertised[:pending_ids] || advertised['pending_ids']
        metadata = advertised[:metadata] || advertised['metadata'] || {}
      else
        state = advertised
        pending_ids = value.respond_to?(:relationship_pending_ids) ? value.relationship_pending_ids : []
        metadata = {}
      end

      records = value.respond_to?(:to_ary) ? value.to_ary : Array(value)
      new(state, records, pending_ids: pending_ids || [], metadata: metadata)
    end
  end

  # One relationship reference found in a serialized document.
  class RelationshipReference
    attr_reader :id, :type

    def initialize(id, type)
      @id = id.to_s
      @type = type.to_s
    end

    def to_h
      { id: id, type: type }
    end
  end

  # The read-side projection of one relationship in a JSON:API document.
  class RelationshipStateSnapshot
    attr_reader :state, :references, :details, :meta

    def initialize(state:, references:, details:, meta:)
      @state = state.to_sym
      @references = references
      @details = details
      @meta = meta
    end
  end

  # Reconciles relationship identifier objects, included details and the
  # explicit load-state metadata produced by {RelationshipState}.
  class RelationshipStateReader
    def initialize(document)
      @document = document || {}
      @included = index_included
    end

    def read(resource_id, relationship_name)
      resource = find_resource(resource_id)
      relationship = find_relationship(resource, relationship_name)
      meta = hash_value(relationship, :meta)
      state = normalize_state(
        meta[:load_state] || meta['load_state'] ||
          meta[:loadState] || meta['loadState']
      ) || infer_state(relationship)

      references = Array(value(relationship, :data)).map do |reference|
        RelationshipReference.new(value(reference, :id), value(reference, :type))
      end
      details = references.map { |reference| @included[[reference.type, reference.id]] }.compact

      RelationshipStateSnapshot.new(
        state: state,
        references: references,
        details: details,
        meta: meta
      )
    end

    private

    def index_included
      Array(value(@document, :included)).each_with_object({}) do |resource, index|
        key = [value(resource, :type).to_s, value(resource, :id).to_s]
        index[key] = resource
      end
    end

    def find_resource(resource_id)
      Array(value(@document, :data)).find do |resource|
        value(resource, :id).to_s == resource_id.to_s
      end
    end

    def find_relationship(resource, relationship_name)
      relationships = hash_value(resource, :relationships)
      hash_value(relationships, relationship_name)
    end

    def normalize_state(state)
      return nil if state.nil? || state.to_s.empty?

      normalized = state.to_s.tr('-', '_')
      return normalized.to_sym if RelationshipState::STATES.include?(normalized.to_sym)
      return :references if normalized == 'references'

      nil
    end

    def infer_state(relationship)
      return :references if value(relationship, :data)
      return :unknown if hash_value(relationship, :meta).any?

      :unknown
    end

    def hash_value(object, key)
      result = value(object, key)
      result.is_a?(Hash) ? result : {}
    end

    def value(object, key)
      return nil unless object.is_a?(Hash)

      object[key] || object[key.to_s] || object[key.to_sym]
    end
  end
end
