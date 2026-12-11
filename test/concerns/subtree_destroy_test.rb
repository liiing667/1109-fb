# frozen_string_literal: true

require_relative '../environment'

# Destroying a whole subtree ("taking a column offline") must be atomic:
# records that are protected from deletion (e.g. archived records whose
# before_destroy callback throws :abort) block the destroy of the entire
# branch instead of being left behind as orphans of a deleted parent.
class SubtreeDestroyTest < ActiveSupport::TestCase
  # Model where records can be protected from deletion by an archiving rule
  def with_protected_tree(options = {}, &block)
    AncestryTestDatabase.with_model(
      {:orphan_strategy => :destroy, :extra_columns => {:archived => :boolean}}.merge(options)
    ) do |model, roots|
      model.class_eval do
        before_destroy :abort_destroy_of_archived

        def abort_destroy_of_archived
          throw :abort if archived
        end
      end
      yield model, roots
    end
  end

  def test_destroy_with_protected_descendant_rolls_back
    with_protected_tree(:depth => 3, :width => 2) do |model, roots|
      root = roots.first.first
      protected_node = root.descendants.last
      protected_node.update!(:archived => true)
      subtree_ids = root.subtree_ids.sort

      error = assert_raises(Ancestry::DestroyAborted) { root.destroy }

      # the error points at the record that really blocked the destroy
      assert_equal protected_node.id, error.record.id
      assert_match protected_node.id.to_s, error.message

      # the whole current navigation is still accessible and unchanged
      root.reload
      refute root.destroyed?
      assert_equal subtree_ids, root.subtree_ids.sort
      assert_equal 14, model.count
      assert_nothing_raised { model.check_ancestry_integrity! }
    end
  end

  def test_destroy_without_protected_records_removes_subtree
    with_protected_tree(:depth => 3, :width => 2) do |model, roots|
      root = roots.first.first
      other_root = roots.last.first
      other_subtree_ids = other_root.subtree_ids.sort

      assert_difference 'model.count', -7 do
        root.destroy
      end

      # no broken links: the rest of the tree is untouched and consistent
      assert_equal other_subtree_ids, other_root.reload.subtree_ids.sort
      assert_nothing_raised { model.check_ancestry_integrity! }
    end
  end

  def test_destroy_empty_nodes
    with_protected_tree do |model|
      root = model.create!
      child = model.create!(:parent => root)

      # an empty directory (leaf) destroys fine
      assert child.destroy
      assert_equal [], root.destroy_blockers
      assert root.subtree_destroyable?
      assert root.destroy
      assert_equal 0, model.count
    end
  end

  def test_destroy_blockers_finds_protected_records_without_touching_tree
    with_protected_tree(:depth => 3, :width => 2) do |model, roots|
      root = roots.first.first
      protected_a = root.children.first
      protected_b = root.descendants.last
      protected_a.update!(:archived => true)
      protected_b.update!(:archived => true)

      refute root.subtree_destroyable?
      blockers = root.destroy_blockers
      assert_equal [protected_a.id, protected_b.id].sort, blockers.map(&:id).sort

      # the pre-check leaves the tree untouched
      assert_equal 14, model.count
      assert protected_a.reload.persisted?
      assert protected_b.reload.persisted?
      assert_nothing_raised { model.check_ancestry_integrity! }

      # branches without protected records report no blockers
      other_root = roots.last.first
      assert_equal [], other_root.destroy_blockers
      assert other_root.subtree_destroyable?
    end
  end

  def test_protected_record_moved_into_branch_after_precheck
    with_protected_tree(:depth => 2, :width => 2) do |model, roots|
      branch = roots.first.first
      protected_node = roots.last.first
      protected_node.update!(:archived => true)

      # the pre-check passes while the protected record is outside the branch
      assert branch.subtree_destroyable?

      # another transaction moves the protected record into the branch
      protected_node.update!(:parent => branch)

      # the actual destroy re-checks the subtree and refuses,
      # leaving the whole branch - including the moved record - intact
      error = assert_raises(Ancestry::DestroyAborted) { branch.destroy }
      assert_equal protected_node.id, error.record.id
      assert model.exists?(branch.id)
      assert_equal branch.id, protected_node.reload.parent_id
      assert_equal 6, model.count
      assert_nothing_raised { model.check_ancestry_integrity! }
    end
  end

  def test_blocked_destroy_rolls_back_counter_cache
    with_protected_tree(:counter_cache => true) do |model|
      root = model.create!
      child = model.create!(:parent => root)
      protected_node = model.create!(:parent => child, :archived => true)

      assert_raises(Ancestry::DestroyAborted) { root.destroy }
      assert_equal 1, root.reload.children_count
      assert_equal 1, child.reload.children_count

      # unprotecting lets the destroy through
      protected_node.update!(:archived => false)
      assert root.subtree_destroyable?
      root.destroy
      assert_equal 0, model.count
    end
  end

  def test_destroy_queries_bounded_by_subtree_size
    AncestryTestDatabase.with_model(:orphan_strategy => :destroy, :depth => 4, :width => 3) do |model, roots|
      # 3 roots x (1 + 3 + 9 + 27) = 120 records in the table
      assert_equal 120, model.count

      # a branch of 13 records (1 + 3 + 9) inside the big tree
      branch = roots.first.first.children.first
      assert_equal 13, branch.subtree.size

      # 1 select for the descendants + 1 delete per record in the subtree.
      # The rest of the tree is never queried.
      assert_queries(14, "destroy subtree of 13 in a tree of 120") do
        branch.destroy
      end

      assert_equal 107, model.count
      assert_nothing_raised { model.check_ancestry_integrity! }
    end
  end
end
