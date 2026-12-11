# frozen_string_literal: true

# Archive "business" directory: each generated path segment is a node, and
# +category+ records the effective classification of that segment. Category is
# intentionally *not* part of the node identity (only the name/parent lineage
# is), so a batch default classification never rejects or duplicates an
# already-persisted directory.
class ArchiveDirectory < ApplicationRecord
  has_closure_tree order: :name

  # Used by the rollback tests to make a later path segment fail on save.
  validate :reject_exploding_segment, if: -> { name == 'boom' }

  private

  def reject_exploding_segment
    errors.add(:base, 'simulated failure on a later path segment')
  end
end
