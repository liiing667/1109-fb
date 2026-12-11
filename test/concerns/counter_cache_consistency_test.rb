# frozen_string_literal: true

require_relative '../environment'

# Regression coverage for sections with two direct-child counts:
#   * materials_count      - every direct material
#   * public_materials_count - only direct materials currently public
#
# A combined save can change both the ancestry parent and the public flag.
# The counter layer must reconcile the real child rows for only the old and
# new parent directories, inside the record's transaction.
class CounterCacheConsistencyTest < ActiveSupport::TestCase
  DUAL_COUNTERS = [
    { :column => :materials_count },
    { :column => :public_materials_count, :where => { :published => true } }
  ].freeze

  def with_dual_counter_model(&block)
    AncestryTestDatabase.with_model(
      :extra_columns => { :published => :boolean, :label => :string },
      :counter_caches => DUAL_COUNTERS
    ) do |model|
      old_section = model.create!(:materials_count => 0, :public_materials_count => 0)
      new_section = model.create!(:materials_count => 0, :public_materials_count => 0)

      moved_photo = model.create!(:parent => old_section, :published => true, :label => "moved")
      staying_public_photo = model.create!(:parent => old_section, :published => true, :label => "staying-public")
      private_photo = model.create!(:parent => old_section, :published => false, :label => "private")
      new_public_photo = model.create!(:parent => new_section, :published => true, :label => "new-public")

      block.call(
        model, old_section, new_section, moved_photo,
        staying_public_photo, private_photo, new_public_photo
      )
    end
  end

  def normalized_sql(sql)
    sql.gsub('"', '').gsub('`', '')
  end

  def test_combined_move_and_unpublish_reconciles_both_directories
    with_dual_counter_model do |model, old_section, new_section, moved_photo,
                                staying_public_photo, _private_photo, _new_public_photo|
      old_before = old_section.reload
      new_before = new_section.reload
      assert_equal 3, old_before.materials_count
      assert_equal 2, old_before.public_materials_count
      assert_equal 1, new_before.materials_count
      assert_equal 1, new_before.public_materials_count

      # A long-lived object/connection may still display the old integers.
      stale_old = model.find(old_section.id)
      stale_new = model.find(new_section.id)
      assert_equal 3, stale_old.materials_count
      assert_equal 2, stale_old.public_materials_count

      # One business operation moves the photo and removes its public flag.
      moved_photo.update!(:parent => new_section, :published => false)

      old_after = old_section.reload
      new_after = new_section.reload

      # Old section loses the moved row from both counts.  The visibility
      # transition must not subtract the same row a second time from the
      # conditional count.
      assert_equal 2, old_after.materials_count
      assert_equal 1, old_after.public_materials_count
      assert_equal(-1, old_after.materials_count - old_before.materials_count)
      assert_equal(-1, old_after.public_materials_count - old_before.public_materials_count)

      # New section gains one total row, but that row is no longer public.
      assert_equal 2, new_after.materials_count
      assert_equal 1, new_after.public_materials_count
      assert_equal(1, new_after.materials_count - new_before.materials_count)
      assert_equal(0, new_after.public_materials_count - new_before.public_materials_count)

      # The persisted columns are the same through a fresh database read.
      assert_equal 2, model.connection.select_value(
        "SELECT materials_count FROM test_nodes WHERE id = #{model.connection.quote(old_section.id)}"
      )
      assert_equal 1, model.connection.select_value(
        "SELECT public_materials_count FROM test_nodes WHERE id = #{model.connection.quote(old_section.id)}"
      )
      assert_equal 2, model.connection.select_value(
        "SELECT materials_count FROM test_nodes WHERE id = #{model.connection.quote(new_section.id)}"
      )
      assert_equal 1, model.connection.select_value(
        "SELECT public_materials_count FROM test_nodes WHERE id = #{model.connection.quote(new_section.id)}"
      )

      # Real relation reads do not depend on the stale cached integer object.
      assert_equal 1, stale_old.accurate_ancestry_counter_count(:public_materials_count)
      assert_equal 1, stale_new.accurate_ancestry_counter_count(:public_materials_count)
      assert_equal 2, stale_old.children.where(:published => true).count +
                      stale_old.children.where(:published => false).count

      # Moving the same photo back and publishing it restores both directories.
      moved_photo.update!(:parent => old_section, :published => true)

      old_restored = old_section.reload
      new_restored = new_section.reload
      assert_equal 3, old_restored.materials_count
      assert_equal 2, old_restored.public_materials_count
      assert_equal 1, new_restored.materials_count
      assert_equal 1, new_restored.public_materials_count
      assert_equal true, moved_photo.reload.published
      assert_equal old_section.id, moved_photo.reload.parent_id

      # The other public photo was never affected by the combined operation.
      assert_equal true, staying_public_photo.reload.published
      assert_equal old_section.id, staying_public_photo.reload.parent_id
    end
  end

  def test_stale_connection_destroy_uses_current_parent
    with_dual_counter_model do |model, old_section, new_section, moved_photo,
                                _staying_public_photo, _private_photo, _new_public_photo|
      # A second request/connection loaded the photo before the combined move.
      stale_photo = model.find(moved_photo.id)

      moved_photo.update!(:parent => new_section, :published => false)

      assert_equal 2, old_section.reload.materials_count
      assert_equal 1, old_section.reload.public_materials_count
      assert_equal 2, new_section.reload.materials_count
      assert_equal 1, new_section.reload.public_materials_count

      # Destroy through the stale object.  The destroy hook must read the row's
      # current parent instead of trusting the stale ancestry in Ruby memory.
      assert stale_photo.destroy

      assert_equal 2, old_section.reload.materials_count
      assert_equal 1, old_section.reload.public_materials_count
      assert_equal 1, new_section.reload.materials_count
      assert_equal 1, new_section.reload.public_materials_count
      refute model.exists?(:id => moved_photo.id)
    end
  end

  def test_same_parent_publicity_change_updates_only_conditional_count
    with_dual_counter_model do |model, old_section, _new_section, _moved_photo,
                                staying_public_photo, _private_photo, new_public_photo|
      other_section = new_public_photo.parent
      other_before = other_section.reload

      staying_public_photo.update!(:published => false)

      old_after = old_section.reload
      other_after = other_section.reload

      assert_equal 3, old_after.materials_count
      assert_equal 1, old_after.public_materials_count
      assert_equal 1, other_after.materials_count
      assert_equal 1, other_after.public_materials_count
      assert_equal other_before.public_materials_count, other_after.public_materials_count

      staying_public_photo.update!(:published => true)
      assert_equal 2, old_section.reload.public_materials_count
    end
  end

  def test_failure_after_counter_reconcile_rolls_back_every_count
    AncestryTestDatabase.with_model(
      :extra_columns => { :published => :boolean, :label => :string },
      :counter_caches => DUAL_COUNTERS
    ) do |model|
      model.class_eval do
        validates :published, :inclusion => { :in => [true, false] }

        after_update :fail_after_counter_reconcile

        def fail_after_counter_reconcile
          raise StandardError, "failure after counter writes" if label == "boom"
        end
      end

      old_section = model.create!(:materials_count => 0, :public_materials_count => 0)
      new_section = model.create!(:materials_count => 0, :public_materials_count => 0)
      boom = model.create!(:parent => old_section, :published => true, :label => "boom")
      model.create!(:parent => old_section, :published => false, :label => "private")

      old_before = old_section.reload
      new_before = new_section.reload
      assert_equal 2, old_before.materials_count
      assert_equal 1, old_before.public_materials_count
      assert_equal 0, new_before.materials_count
      assert_equal 0, new_before.public_materials_count

      error = assert_raises(StandardError) do
        boom.update!(:parent => new_section, :published => false)
      end
      assert_match(/failure after counter writes/, error.message)

      old_after = old_section.reload
      new_after = new_section.reload
      assert_equal 2, old_after.materials_count
      assert_equal 1, old_after.public_materials_count
      assert_equal 0, new_after.materials_count
      assert_equal 0, new_after.public_materials_count
      assert_equal old_section.id, boom.reload.parent_id
      assert_equal true, boom.reload.published
      assert_equal "boom", boom.reload.label

      # A validation failure before the save also leaves counts intact.
      assert_raises(ActiveRecord::RecordInvalid) do
        boom.update!(:published => nil)
      end
      assert_equal 1, old_section.reload.public_materials_count
    end
  end

  def test_counter_writes_are_bounded_to_affected_directories
    AncestryTestDatabase.with_model(
      :extra_columns => { :published => :boolean },
      :counter_caches => DUAL_COUNTERS
    ) do |model|
      sections = Array.new(12) { |index| model.create!(:materials_count => 0, :public_materials_count => 0, :label => "section-#{index}") }

      sections.each_with_index do |section, section_index|
        4.times do |index|
          model.create!(
            :parent => section,
            :published => index.even?,
            :label => "photo-#{section_index}-#{index}"
          )
        end
      end

      assert_equal 12, sections.size
      assert_equal 72, model.count
      assert_equal 60, model.where.not(:id => sections.map(&:id)).count
      sections.each do |section|
        assert_equal 4, section.reload.materials_count
        assert_equal 2, section.reload.public_materials_count
      end

      old_section = sections.first
      new_section = sections.second
      moved_photo = old_section.children.order(:id).first

      queries = []
      ActiveSupport::Notifications.subscribed(
        lambda do |_name, _start, _finish, _id, payload|
        queries << payload[:sql] if payload[:sql] && !payload[:cached]
        end,
        "sql.active_record"
      ) do
        moved_photo.update!(:parent => new_section, :published => false)
      end

      counter_updates = queries.select { |sql| normalized_sql(sql).include?("UPDATE test_nodes SET materials_count = CASE") }
      assert_equal 1, counter_updates.size, "one bounded bulk counter update should be issued"
      counter_sql = normalized_sql(counter_updates.first)
      assert_includes counter_sql, "public_materials_count = CASE"
      assert_match(/WHERE test_nodes\.id IN \(([^)]*)\)/, counter_sql)
      affected_ids = counter_sql[/WHERE test_nodes\.id IN \(([^)]*)\)/, 1]
                      .split(",")
                      .map { |value| value.strip.to_i }
      assert_equal [old_section.id, new_section.id].sort, affected_ids.sort

      unaffected_ids = sections.map(&:id) - [old_section.id, new_section.id]
      unaffected_ids.each { |section_id| refute_includes affected_ids, section_id }

      # The grouped count query is also restricted to the two child ancestry paths.
      count_queries = queries.select { |sql| normalized_sql(sql).include?("GROUP BY") && normalized_sql(sql).include?("published") }
      assert_operator count_queries.size, :>=, 1

      old_section.reload
      new_section.reload
      assert_equal 3, old_section.materials_count
      assert_equal 1, old_section.public_materials_count
      assert_equal 5, new_section.materials_count
      assert_equal 2, new_section.public_materials_count

      # Corrupt every cached column. A targeted repair touches only the named section.
      model.update_all(:materials_count => 0, :public_materials_count => 0)
      model.rebuild_ancestry_counter_caches!([old_section.id])

      assert_equal 3, old_section.reload.materials_count
      assert_equal 1, old_section.reload.public_materials_count
      sections.second.reload
      assert_equal 0, sections.second.materials_count
      assert_equal 0, sections.second.public_materials_count
      sections.third.reload
      assert_equal 0, sections.third.materials_count

      # Full repair is available for bulk corrections and reconciles every node.
      assert_equal 72, model.rebuild_ancestry_counter_caches!
      sections.each do |section|
        section.reload
        expected_total = section.id == old_section.id ? 3 : (section.id == new_section.id ? 5 : 4)
        expected_public = section.id == old_section.id ? 1 : 2
        assert_equal expected_total, section.materials_count, "section #{section.id} total"
        assert_equal expected_public, section.public_materials_count, "section #{section.id} public"
      end
    end
  end

  def test_proc_predicate_and_live_count_api
    AncestryTestDatabase.with_model(
      :extra_columns => { :published => :boolean },
      :counter_caches => [
        { :column => :public_count, :scope => ->(children) { children.where(:published => true) } }
      ]
    ) do |model|
      section = model.create!(:public_count => 0)
      model.create!(:parent => section, :published => true)
      model.create!(:parent => section, :published => true)
      model.create!(:parent => section, :published => false)

      assert_equal 2, section.reload.public_count
      assert_equal 2, section.accurate_ancestry_counter_count(:public_count)

      section.children.where(:published => true).update_all(:published => false)
      assert_equal 2, section.reload.public_count, "cached column is stale after bypass callback bulk update"
      assert_equal 0, section.accurate_ancestry_counter_count(:public_count)

      section.rebuild_ancestry_counter_caches!
      assert_equal 0, section.reload.public_count
    end
  end

  def test_advanced_hash_counter_cache_option_is_supported
    AncestryTestDatabase.with_model(
      :extra_columns => { :published => :boolean },
      :counter_cache => {
        :all_count => true,
        :public_count => { :published => true }
      }
    ) do |model|
      section = model.create!(:all_count => 0, :public_count => 0)
      model.create!(:parent => section, :published => true)
      model.create!(:parent => section, :published => false)

      assert_equal 2, section.reload.all_count
      assert_equal 1, section.reload.public_count

      photo = section.children.where(:published => true).first
      photo.update!(:published => false)
      assert_equal 2, section.reload.all_count
      assert_equal 0, section.reload.public_count
    end
  end

  def test_legacy_total_counter_coexists_with_predicate_counter
    AncestryTestDatabase.with_model(
      :extra_columns => { :published => :boolean },
      :counter_cache => true,
      :counter_caches => [
        { :column => :public_materials_count, :where => { :published => true } }
      ]
    ) do |model|
      old_section = model.create!
      new_section = model.create!
      moved_photo = model.create!(:parent => old_section, :published => true)
      model.create!(:parent => old_section, :published => true)
      model.create!(:parent => old_section, :published => false)
      model.create!(:parent => new_section, :published => true)

      assert_equal 3, old_section.reload.children_count
      assert_equal 2, old_section.reload.public_materials_count
      assert_equal 1, new_section.reload.children_count
      assert_equal 1, new_section.reload.public_materials_count

      moved_photo.update!(:parent => new_section, :published => false)

      assert_equal 2, old_section.reload.children_count
      assert_equal 1, old_section.reload.public_materials_count
      assert_equal 2, new_section.reload.children_count
      assert_equal 1, new_section.reload.public_materials_count

      # The legacy incremental total and the reconciled predicate count agree
      # with direct database relations after the combined save.
      assert_equal old_section.children.count, old_section.reload.children_count
      assert_equal old_section.children.where(:published => true).count,
                   old_section.reload.public_materials_count
      assert_equal new_section.children.count, new_section.reload.children_count
      assert_equal new_section.children.where(:published => true).count,
                   new_section.reload.public_materials_count
    end
  end
end
