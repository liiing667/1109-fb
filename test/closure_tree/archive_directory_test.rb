# frozen_string_literal: true

require 'test_helper'

describe ArchiveDirectory do
  before do
    ArchiveDirectory.delete_all
    ArchiveDirectoryHierarchy.delete_all
  end

  def categories_for(leaf)
    leaf.self_and_ancestors.reverse.map(&:category)
  end

  def names_for(leaf)
    leaf.self_and_ancestors.reverse.map(&:name)
  end

  describe 'default classification on a batch' do
    it 'applies the batch classification to every newly created segment' do
      leaf = ArchiveDirectory.find_or_create_by_path(%w[2026 finance invoices], category: 'cold')

      assert_equal %w[2026 finance invoices], names_for(leaf)
      assert_equal %w[cold cold cold], categories_for(leaf)
      assert_equal 3, ArchiveDirectory.count
    end

    it 'does not let the batch classification overflow into already existing directories' do
      # First round: pre-existing tree, rooted at a differently classified node.
      ArchiveDirectory.find_or_create_by_path(%w[2026 finance invoices], category: 'warm')

      # Second round: same path, different batch default classification.
      leaf = ArchiveDirectory.find_or_create_by_path(%w[2026 finance invoices], category: 'cold')

      # The pre-existing tree is reused as-is — no same-named spillover nodes.
      assert_equal 3, ArchiveDirectory.count
      assert_equal %w[warm warm warm], categories_for(leaf)
      assert_equal 1, ArchiveDirectory.where(name: '2026').count
    end

    it 'keeps the report stable across restoration rounds (half inherited, half pre-existing)' do
      ArchiveDirectory.find_or_create_by_path(%w[archive 2025 q1], category: 'first-round')

      # Extend, rather than replace, with a new batch default.
      leaf = ArchiveDirectory.find_or_create_by_path(%w[archive 2025 q1 q2], category: 'second-round')

      assert_equal({ 'archive' => 'first-round',
                     '2025' => 'first-round',
                     'q1' => 'first-round',
                     'q2' => 'second-round' },
                   names_for(leaf).zip(categories_for(leaf)).to_h)
      assert_equal 4, ArchiveDirectory.count
    end
  end

  describe 'per-segment (local) classification overrides' do
    it 'lets a segment specify its own classification while others keep the default' do
      path = [
        { name: 'archive', category: 'root-cat' },
        { name: '2026' },
        { name: 'finance', category: 'invoice-cat' },
        { name: 'invoices' }
      ]

      leaf = ArchiveDirectory.find_or_create_by_path(path, category: 'default-cat')

      assert_equal %w[root-cat default-cat invoice-cat default-cat], categories_for(leaf)
      assert_equal 4, ArchiveDirectory.count
    end

    it 'only applies local overrides to newly created segments, leaving covered nodes untouched' do
      # Pre-existing middle node with its own historical classification.
      ArchiveDirectory.find_or_create_by_path(%w[archive 2026], category: 'history')

      path = [
        { name: 'archive' },
        { name: '2026' },
        { name: 'finance', category: 'new-finance' },
        { name: 'invoices' }
      ]
      leaf = ArchiveDirectory.find_or_create_by_path(path, category: 'default-cat')

      assert_equal({ 'archive' => 'history',
                     '2026' => 'history',
                     'finance' => 'new-finance',
                     'invoices' => 'default-cat' },
                   names_for(leaf).zip(categories_for(leaf)).to_h)
      assert_equal 4, ArchiveDirectory.count
    end
  end

  describe 'selection results in the database' do
    it 'ignores classification when selecting, for both string and hash paths' do
      created = ArchiveDirectory.find_or_create_by_path(%w[archive 2026 invoices], category: 'warm')

      assert_equal created, ArchiveDirectory.find_by_path(%w[archive 2026 invoices], category: 'cold')
      assert_equal created,
                   ArchiveDirectory.find_by_path([
                                                   { name: 'archive', category: 'cold' },
                                                   { name: '2026', category: 'cold' },
                                                   { name: 'invoices', category: 'cold' }
                                                 ])
      assert_nil ArchiveDirectory.find_by_path(%w[archive missing invoices], category: 'warm')
    end

    it 'records the effective classification on every persisted path segment' do
      leaf = ArchiveDirectory.find_or_create_by_path(
        [
          { name: 'a', category: 'cat-a' },
          { name: 'b', category: 'cat-b' },
          { name: 'c' }
        ],
        category: 'fallback'
      )

      effective = ArchiveDirectory.where(name: %w[a b c]).index_by(&:name)
      assert_equal 'cat-a', effective['a'].category
      assert_equal 'cat-b', effective['b'].category
      assert_equal 'fallback', effective['c'].category
      assert_equal leaf, effective['c']
    end
  end

  describe 'rejection of an existing node with a different identity' do
    it 'treats a different STI type as a distinct identity even with the same name' do
      Label.delete_all
      LabelHierarchy.delete_all

      date_root = DateLabel.find_or_create_by_path(%w[shared segment])
      plain_root = Label.find_or_create_by_path(%w[shared segment])

      refute_equal date_root, plain_root
      assert_equal 2, Label.where(name: 'shared').count # one DateLabel root, one Label root
      assert_equal DateLabel, date_root.class
      # Same identity (type + name) still converges on the existing node:
      assert_equal date_root, DateLabel.find_or_create_by_path(%w[shared segment])
    end
  end

  describe 'failure on a later segment' do
    it 'rolls the whole batch back and leaves no partial tree' do
      assert_raises(ActiveRecord::RecordInvalid) do
        ArchiveDirectory.find_or_create_by_path(%w[archive 2026 boom], category: 'cold')
      end

      assert_equal 0, ArchiveDirectory.count
      assert_equal 0, ArchiveDirectoryHierarchy.count
      assert_nil ArchiveDirectory.find_by_path(%w[archive])
    end

    it 'rolls back newly created segments but preserves the pre-existing prefix' do
      ArchiveDirectory.find_or_create_by_path(%w[archive 2026], category: 'warm')

      assert_raises(ActiveRecord::RecordInvalid) do
        ArchiveDirectory.find_or_create_by_path(%w[archive 2026 boom], category: 'cold')
      end

      assert_equal %w[archive 2026], ArchiveDirectory.order(:name).pluck(:name)
      assert_equal 2, ArchiveDirectoryHierarchy.count
      assert_nil ArchiveDirectory.find_by_path(%w[archive 2026 boom])
    end
  end

  describe 'concurrent creation of the same first two levels' do
    it 'converges on one shared pair of intermediate nodes' do
      skip('SQLite does not exercise advisory locks concurrently') if sqlite?

      threads = 5.times.map do
        Thread.new do
          ActiveRecord::Base.connection_pool.with_connection do
            ArchiveDirectory.find_or_create_by_path(%w[shared-root level-1 leaf], category: 'cold')
          end
        end
      end
      threads.each { |thread| thread.join(30) or flunk('worker did not finish in time') }
      threads.each { |thread| raise thread.exception if thread.exception }

      assert_equal 1, ArchiveDirectory.where(name: 'shared-root').count
      assert_equal 1, ArchiveDirectory.where(name: 'level-1').count
      assert_equal 1, ArchiveDirectory.where(name: 'leaf').count
      leaf = ArchiveDirectory.find_by_path(%w[shared-root level-1 leaf])
      assert_equal %w[shared-root level-1 leaf], names_for(leaf)
    end

    it 'serializes through the advisory lock even without real parallelism' do
      # Works on every adapter, including SQLite: re-enter the creation path
      # twice and assert the lock-internal re-check reuses the first node.
      first = ArchiveDirectory.find_or_create_by_path(%w[root level-1], category: 'a')
      second = ArchiveDirectory.find_or_create_by_path(%w[root level-1], category: 'b')

      assert_equal first, second
      assert_equal 2, ArchiveDirectory.count
      assert_equal 'a', second.reload.category
    end
  end

  describe 'large plans where most directories already exist' do
    it 'only creates and verifies the branches that genuinely need changes' do
      ArchiveDirectory.find_or_create_by_path(%w[a b c d e], category: 'warm')

      queries = sql_queries do
        ArchiveDirectory.find_or_create_by_path(%w[a b c d e], category: 'cold')
      end

      # Every segment is verified (one SELECT each), but nothing has to be
      # inserted, and no full-tree scan beyond the path length is needed.
      assert_empty queries.grep(/\AINSERT/i)
      assert_operator queries.size, :<=, 6
      assert_equal 5, ArchiveDirectory.count
    end

    it 'reuses the long existing prefix and only inserts the missing tail' do
      ArchiveDirectory.find_or_create_by_path(%w[a b c], category: 'warm')

      queries = sql_queries do
        @leaf = ArchiveDirectory.find_or_create_by_path(%w[a b c d e], category: 'cold')
      end

      inserts = queries.grep(/\AINSERT/i)
      # Two new model rows (d, e) and their closure-tree hierarchy rows.
      assert(inserts.any?, 'expected the missing tail segments to be created')
      assert_equal 5, ArchiveDirectory.count
      assert_equal %w[warm warm warm cold cold], categories_for(@leaf)
      assert_equal %w[a b c d e], names_for(@leaf)
    end
  end
end
