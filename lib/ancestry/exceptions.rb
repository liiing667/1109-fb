# frozen_string_literal: true

module Ancestry
  class AncestryException < RuntimeError
  end

  class AncestryIntegrityException < AncestryException
  end

  # Raised when a record inside a subtree that is being destroyed refuses
  # to be destroyed (e.g. a before_destroy callback threw :abort).
  # The whole destroy runs in a single transaction, so it is rolled back
  # and the tree is left untouched. The record that blocked the destroy
  # is available as #record.
  class DestroyAborted < AncestryException
    attr_reader :record

    def initialize(record)
      @record = record
      super(I18n.t("ancestry.destroy_aborted", :class_name => record.class.name, :id => record.id))
    end
  end
end
