# frozen_string_literal: true

require 'test_helper'

describe 'path lookup' do
  before do
    Tag.delete_all
    Tag.hierarchy_class.delete_all
  end

  it 'returns the deepest record for a path hundreds of segments deep' do
    path = (1..120).map { |number| "level-#{number}" }
    leaf = Tag.find_or_create_by_path(path)

    assert_equal path, leaf.ancestry_path
    assert_equal leaf, Tag.find_by_path(path)
    assert_equal [leaf], Tag.find_all_by_path(path)

    missing_middle = path.dup
    missing_middle[75] = 'missing-middle'
    assert_nil Tag.find_by_path(missing_middle)
    assert_empty Tag.find_all_by_path(missing_middle)
  end

  it 'does not issue one query per segment for a long path' do
    path = (1..100).map { |number| "level-#{number}" }
    leaf = Tag.find_or_create_by_path(path)

    # max_join_tables defaults to 50, so 100 segments are two bounded queries.
    assert_database_queries_count(2) do
      assert_equal leaf, Tag.find_by_path(path)
    end
  end

  it 'keeps every SQL statement within the configured join limit' do
    path = (1..95).map { |number| "level-#{number}" }
    leaf = Tag.find_or_create_by_path(path)

    Tag._ct.stub(:max_join_tables, 10) do
      queries = sql_queries do
        assert_equal leaf, Tag.find_by_path(path)
      end

      assert_equal 10, queries.size
      queries.each do |sql|
        assert_operator sql.scan(/\bJOIN\b/i).size, :<=, 9, sql
      end
    end
  end

  it 'returns the exact matching branch when the same names exist elsewhere' do
    first_root = Tag.create!(name: 'root')
    first_x = Tag.create!(name: 'x', parent: first_root)
    first_leaf = Tag.create!(name: 'leaf', parent: first_x)

    second_root = Tag.create!(name: 'root')
    second_y = Tag.create!(name: 'y', parent: second_root)
    second_leaf = Tag.create!(name: 'leaf', parent: second_y)

    assert_equal first_leaf, Tag.find_by_path(%w[root x leaf])
    assert_equal second_leaf, Tag.find_by_path(%w[root y leaf])
    assert_equal [first_leaf], Tag.find_all_by_path(%w[root x leaf])
    assert_equal [first_leaf], first_root.find_all_by_path(%w[x leaf])
    assert_equal first_leaf, first_x.find_by_path(%w[leaf])
  end

  it 'reports every exact match instead of silently choosing one branch' do
    first_root = Tag.create!(name: 'shared')
    first_branch = Tag.create!(name: 'branch', parent: first_root)
    first_leaf = Tag.create!(name: 'leaf', parent: first_branch)

    second_root = Tag.create!(name: 'shared')
    second_branch = Tag.create!(name: 'branch', parent: second_root)
    second_leaf = Tag.create!(name: 'leaf', parent: second_branch)

    error = assert_raises(ClosureTree::AmbiguousPathError) do
      Tag.find_by_path(%w[shared branch leaf])
    end

    assert_equal [first_leaf, second_leaf], error.matches
    assert_equal [first_leaf, second_leaf], Tag.find_all_by_path(%w[shared branch leaf])
    assert_equal first_leaf, Tag.find_by_path(%w[shared branch leaf], {}, nil, on_ambiguity: :first)
    assert_equal second_leaf, Tag.find_by_path(%w[shared branch leaf], {}, nil, on_ambiguity: :last)
    assert_equal [first_leaf, second_leaf],
                 Tag.find_by_path(%w[shared branch leaf], {}, nil, on_ambiguity: :all)
  end

  it 'follows a node after it moves and does not keep the old path' do
    root = Tag.create!(name: 'root')
    old_parent = Tag.create!(name: 'old', parent: root)
    new_parent = Tag.create!(name: 'new', parent: root)
    leaf = Tag.create!(name: 'file', parent: old_parent)

    new_parent.add_child(leaf)

    assert_nil Tag.find_by_path(%w[root old file])
    assert_equal leaf.reload, Tag.find_by_path(%w[root new file])

    replacement = Tag.create!(name: 'file', parent: old_parent)
    assert_equal replacement, Tag.find_by_path(%w[root old file])
  end

  it 'returns no match when an intermediate segment is missing' do
    Tag.find_or_create_by_path(%w[a b c])

    assert_nil Tag.find_by_path(%w[a missing c])
    assert_empty Tag.find_all_by_path(%w[a missing c])
  end

  it 'keeps short path results in primary-key order' do
    first_root = Tag.create!(name: 'duplicate')
    first_child = Tag.create!(name: 'child', parent: first_root)
    second_root = Tag.create!(name: 'duplicate')
    second_child = Tag.create!(name: 'child', parent: second_root)

    assert_equal [first_root, second_root], Tag.find_all_by_path(%w[duplicate])
    assert_equal [first_child, second_child], Tag.find_all_by_path(%w[duplicate child])
    assert_equal first_child, Tag.find_by_path(%w[duplicate child], {}, nil, on_ambiguity: :first)
  end
end
