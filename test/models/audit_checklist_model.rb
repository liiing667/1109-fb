# frozen_string_literal: true

# Stand-ins for the Active Record models referenced by an audit checklist.
#
# A checklist mixes GlobalIDs of several business models (body documents and
# supplement documents), and only some of them have the associations worth
# eager loading. These models record every finder call so tests can assert the
# real access pattern: which ids were queried per model class, how many SQL
# round trips happened and which associations were eager loaded.
module ChecklistModel
  def self.included(base)
    base.extend(ClassMethods)
    base.reset_query_log!
  end

  module ClassMethods
    def reset_query_log!
      @query_log = []
      @includes_log = []
    end

    def query_log
      @query_log || (superclass.respond_to?(:query_log) ? superclass.query_log : [])
    end

    def includes_log
      @includes_log || (superclass.respond_to?(:includes_log) ? superclass.includes_log : [])
    end

    def primary_key
      :id
    end

    # Mimics an Active Record relation returned by Model.includes(...): it
    # remembers the requested associations and answers find/where itself.
    def includes(relationships)
      includes_log << relationships
      IncludedRelation.new(self, relationships)
    end

    def find(id_or_ids)
      if id_or_ids.is_a?(Array)
        query_log << [:find, id_or_ids.map(&:to_s)]
        id_or_ids.map { |id| new(id.to_s) }
      else
        query_log << [:find, [id_or_ids.to_s]]
        new(id_or_ids.to_s)
      end
    end

    def where(conditions)
      ids = Array(conditions[primary_key]).map(&:to_s)
      query_log << [:where, ids - missing_ids]
      (ids - missing_ids).map { |id| new(id) }
    end

    def missing_ids
      const_defined?(:MISSING_IDS) ? const_get(:MISSING_IDS) : []
    end
  end

  class IncludedRelation
    def initialize(model_class, relationships)
      @model_class = model_class
      @relationships = relationships
    end

    def find(ids)
      @model_class.query_log << [:find, Array(ids).map(&:to_s)]
      Array(ids).map { |id| @model_class.new(id.to_s) }
    end

    def where(conditions)
      ids = Array(conditions[@model_class.primary_key]).map(&:to_s)
      @model_class.query_log << [:where, ids - @model_class.missing_ids]
      (ids - @model_class.missing_ids).map { |id| @model_class.new(id) }
    end
  end

  attr_reader :id

  def initialize(id)
    @id = id.to_s
  end

  def ==(other)
    other.is_a?(self.class) && id == other.id
  end
end

# A body document: has a +:attachments+ association worth eager loading.
class BodyDocument
  include GlobalID::Identification
  include ChecklistModel

  MISSING_IDS = %w[gone].freeze
end

class BodyDocument::Revision < BodyDocument
end

# A supplement document: no +:attachments+ association, only +:sender+.
class SupplementDocument
  include GlobalID::Identification
  include ChecklistModel
end

# A model exercising an association exposed through a shared module.
module Archivable
end

class ArchivedDocument
  include GlobalID::Identification
  include ChecklistModel
  include Archivable
end
