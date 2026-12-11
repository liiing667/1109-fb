# frozen_string_literal: true

require_relative '../test_helper'

class SharedObjectSerializationTest < Minitest::Test
  class Node
    attr_accessor :id, :name, :summary, :backref, :approval_status, :children, :parent

    def initialize(id, name, summary: nil, backref: nil, approval_status: nil)
      @id = id
      @name = name
      @summary = summary
      @backref = backref
      @approval_status = approval_status
      @children = []
      @parent = nil
    end

    # Two independent objects can compare equal while having different identities.
    def ==(other)
      other.is_a?(Node) && name == other.name
    end
    alias eql? ==

    def hash
      name.hash
    end
  end

  class NodeResource
    include Alba::Resource

    attributes :id, :name, :summary, :backref
    has_many :children, resource: 'SharedObjectSerializationTest::NodeResource'
    one :parent, resource: 'SharedObjectSerializationTest::NodeResource'
  end

  class ReferenceResource
    include Alba::Resource

    attributes :id, :name, :summary, :backref
  end

  class AttachmentResource
    include Alba::Resource

    attributes :id, :name, :summary, :backref, :approval_status
  end

  class Material
    attr_accessor :id, :name, :reference, :attachment

    def initialize(id, name)
      @id = id
      @name = name
    end
  end

  class MaterialResource
    include Alba::Resource

    attributes :id, :name
    one :reference, resource: 'SharedObjectSerializationTest::ReferenceResource'
    one :attachment, resource: 'SharedObjectSerializationTest::AttachmentResource'
  end

  def test_bidirectional_relationship_terminates_without_partial_reference
    root = Node.new(1, 'root')
    child = Node.new(2, 'child', summary: 'child summary')
    root.children = [child]
    child.parent = root

    result = NodeResource.new(root).to_h

    assert_equal 1, result['id']
    assert_equal 'child summary', result.dig('children', 0, 'summary')
    refute result.dig('children', 0).key?('parent')
  end

  def test_two_edges_to_the_same_object_reuse_the_completed_result
    shared = Node.new(2, 'shared')
    root = Node.new(1, 'root')
    root.children = [shared, shared]

    result = NodeResource.new(root).to_h

    assert_equal 2, result['children'].size
    assert_same result['children'][0], result['children'][1]
  end

  def test_independent_objects_with_the_same_name_are_not_conflated
    first = Node.new(2, 'same name')
    second = Node.new(3, 'same name')
    assert_equal first, second

    root = Node.new(1, 'root')
    root.children = [first, second]

    result = NodeResource.new(root).to_h

    refute_same result['children'][0], result['children'][1]
    assert_equal 2, result['children'][0]['id']
    assert_equal 3, result['children'][1]['id']
  end

  def test_empty_relationship_stays_empty
    root = Node.new(1, 'root')

    result = NodeResource.new(root).to_h

    assert_equal [], result['children']
  end

  def test_the_same_object_can_be_rendered_by_different_relations
    attachment = Node.new(2, 'attachment', summary: 'public summary', approval_status: 'approved')
    material = Material.new(1, 'material')
    material.reference = attachment
    material.attachment = attachment

    result = MaterialResource.new(material).to_h

    assert_equal 'public summary', result.dig('reference', 'summary')
    refute result['reference'].key?('approval_status')
    assert_equal 'approved', result.dig('attachment', 'approval_status')
    refute_same result['reference'], result['attachment']
  end

  def test_large_shared_collection_allocates_one_result_per_object
    shared = Node.new(2, 'shared')
    root = Node.new(1, 'root')
    root.children = Array.new(100, shared)

    result = NodeResource.new(root).to_h

    assert_equal 100, result['children'].size
    assert_equal 1, result['children'].map(&:object_id).uniq.size
  end

  def test_hashify_collection_shares_the_context_between_items
    shared = Node.new(2, 'shared')
    first = Node.new(3, 'first')
    second = Node.new(4, 'second')
    first.children = [shared]
    second.children = [shared]

    result = Alba.hashify([first, second], with: NodeResource)

    assert_same result[0]['children'][0], result[1]['children'][0]
  end
end
