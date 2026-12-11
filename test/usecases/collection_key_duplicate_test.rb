# frozen_string_literal: true

require_relative '../test_helper'

class CollectionKeyDuplicateTest < Minitest::Test
  class Document
    attr_reader :id, :version, :status, :body

    def initialize(id, version, status, body = 'body')
      @id = id
      @version = version
      @status = status
      @body = body
    end
  end

  class DocumentResource
    include Alba::Resource

    collection_key :id

    attributes :id, :version, :status, :body
  end

  class GroupedDocumentResource < DocumentResource
    collection_key :id, group: true
  end

  class NonUniqueDocumentResource < DocumentResource
    collection_key :id, unique: false
  end

  class UniqueDocumentResource < DocumentResource
    collection_key :id, unique: true
  end

  def setup
    Alba.stringify_keys!
    @final = Document.new(1, 1, 'final')
    @approved = Document.new(1, 2, 'approved')
    @other = Document.new(2, 1, 'final')
  end

  def test_duplicated_keys_are_grouped_without_losing_versions
    assert_equal(
      '{"1":[{"id":1,"version":1,"status":"final","body":"body"},' \
      '{"id":1,"version":2,"status":"approved","body":"body"}],' \
      '"2":{"id":2,"version":1,"status":"final","body":"body"}}',
      DocumentResource.new([@final, @other, @approved]).serialize
    )
  end

  def test_group_option_always_returns_arrays
    assert_equal(
      '{"1":[{"id":1,"version":1,"status":"final","body":"body"},' \
      '{"id":1,"version":2,"status":"approved","body":"body"}],' \
      '"2":[{"id":2,"version":1,"status":"final","body":"body"}]}',
      GroupedDocumentResource.new([@final, @other, @approved]).serialize
    )
  end

  def test_unique_false_option_always_returns_arrays
    assert_equal(
      GroupedDocumentResource.new([@final, @other, @approved]).to_h,
      NonUniqueDocumentResource.new([@final, @other, @approved]).to_h
    )
  end

  def test_unique_option_keeps_legacy_last_value_wins_behavior
    assert_equal(
      '{"1":{"id":1,"version":2,"status":"approved","body":"body"},"2":{"id":2,"version":1,"status":"final","body":"body"}}',
      UniqueDocumentResource.new([@final, @other, @approved]).serialize
    )
  end

  def test_input_order_does_not_choose_which_version_is_dropped # rubocop:disable Minitest/MultipleAssertions
    result = DocumentResource.new([@approved, @final]).to_h

    assert_equal 2, result[1].size
    assert_equal [@approved, @final].map { |document| [document.version, document.status] },
                 result[1].map { |document| [document['version'], document['status']] }
  end

  def test_missing_collection_key_is_kept
    missing = Document.new(nil, 1, 'final')

    result = DocumentResource.new([missing, missing]).to_h

    assert_equal 2, result[nil].size
  end

  def test_alba_serialize_collection_uses_collection_key
    assert_equal(
      '{"1":[{"id":1,"version":1,"status":"final","body":"body"},' \
      '{"id":1,"version":2,"status":"approved","body":"body"}]}',
      Alba.serialize([@final, @approved], with: DocumentResource)
    )
  end

  def test_alba_serialize_collection_with_root_key_uses_collection_key
    assert_equal(
      '{"docs":{"1":[{"id":1,"version":1,"status":"final","body":"body"},' \
      '{"id":1,"version":2,"status":"approved","body":"body"}]}}',
      Alba.serialize([@final, @approved], with: DocumentResource, root_key: :docs)
    )
  end

  def test_alba_serialize_collection_with_block_uses_collection_key
    assert_equal(
      '{"1":[{"id":1,"version":1},{"id":1,"version":2}]}',
      Alba.serialize([@final, @approved]) do
        collection_key :id
        attributes :id, :version
      end
    )
  end

  def test_filtering_does_not_change_the_group_order
    resource = Class.new(DocumentResource) do
      def select(key, _value, _attribute)
        key.to_s != 'body'
      end
    end

    result = resource.new([@final, @approved]).to_h

    assert_equal %w[final approved], result[1].map { |document| document['status'] }
  end
end
