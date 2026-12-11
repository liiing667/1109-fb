# frozen_string_literal: true

require 'spec_helper'

class RelationshipStateAttachment
  attr_reader :id, :name, :detail_reads

  class << self
    attr_accessor :detail_reads_total
  end

  self.detail_reads_total = 0

  def initialize(id, name, detail = nil)
    @id = id
    @name = name
    @detail = detail
    @detail_reads = 0
  end

  def detail
    @detail_reads += 1
    self.class.detail_reads_total += 1
    @detail ||= "detail for #{id}"
  end
end

class RelationshipStateMaterial
  attr_reader :id, :title, :state, :attachments, :pending_ids, :block_calls

  def initialize(id:, state:, attachments: [], pending_ids: [])
    @id = id
    @title = "Material #{id}"
    @state = state
    @attachments = attachments
    @pending_ids = pending_ids
    @block_calls = 0
  end

  def attachment_relationship
    @block_calls += 1

    case state
    when FastJsonapi::RelationshipState::UNKNOWN
      FastJsonapi::RelationshipState.unknown(backend: 'attachment-index-not-ready')
    when FastJsonapi::RelationshipState::EMPTY
      FastJsonapi::RelationshipState.empty
    when FastJsonapi::RelationshipState::LOADED
      FastJsonapi::RelationshipState.loaded(attachments)
    when FastJsonapi::RelationshipState::PARTIAL
      FastJsonapi::RelationshipState.partial(attachments, pending_ids)
    else
      raise ArgumentError, "Unsupported state: #{state}"
    end
  end

  # The original direct association usage must keep working.
  def direct_attachments
    attachments
  end
end

class RelationshipStateAttachmentSerializer
  include JSONAPI::Serializer

  set_type :attachment

  attributes :name, :detail
end

class RelationshipStateMaterialSerializer
  include JSONAPI::Serializer

  set_type :material

  attributes :title

  has_many :attachments, serializer: RelationshipStateAttachmentSerializer do |material, _params|
    material.attachment_relationship
  end
end

class DirectRelationshipStateMaterialSerializer
  include JSONAPI::Serializer

  set_type :material

  attributes :title

  has_many :attachments, serializer: RelationshipStateAttachmentSerializer do |material|
    material.direct_attachments
  end
end

class RelationshipStateIdOnlyAttachmentSerializer
  include JSONAPI::Serializer

  set_type :attachment
end

class RelationshipStateIdOnlyMaterial
  attr_reader :id, :attachment_ids, :full_association_calls

  def initialize(id, attachment_ids)
    @id = id
    @attachment_ids = attachment_ids
    @full_association_calls = 0
  end

  def attachments
    @full_association_calls += 1
    []
  end
end

class RelationshipStateIdOnlyMaterialSerializer
  include JSONAPI::Serializer

  set_type :material

  has_many :attachments, serializer: RelationshipStateIdOnlyAttachmentSerializer
end

RSpec.describe FastJsonapi::Relationship do
  before do
    RelationshipStateAttachment.detail_reads_total = 0
  end

  def serialize_material(material, options = {})
    RelationshipStateMaterialSerializer.new(material, options).serializable_hash.as_json
  end

  def relationship_for(document, name = 'attachments')
    document.dig('data', 'relationships', name)
  end

  describe FastJsonapi::RelationshipState do
    it 'builds explicit state metadata' do
      state = FastJsonapi::RelationshipState.partial([:ready], ['pending-1'], source: 'indexer')

      expect(state.state).to eq(:partial)
      expect(state.records).to eq([:ready])
      expect(state.pending_ids).to eq(['pending-1'])
      expect(state.to_a).to eq([:ready])
      expect(state.to_ary).to eq([:ready])
      expect(state.size).to eq(1)
      expect(state).not_to be_empty
      expect(state.map(&:to_s)).to eq(['ready'])
      expect(state.each.to_a).to eq([:ready])
      expect(state.state_meta).to eq(
        load_state: :partial,
        ready_count: 1,
        pending_count: 1,
        pending_ids: ['pending-1'],
        source: 'indexer'
      )

      expect(FastJsonapi::RelationshipState.unknown.state_meta[:load_state]).to eq(:unknown)
      expect(FastJsonapi::RelationshipState.empty.state_meta[:load_state]).to eq(:empty)
      expect(FastJsonapi::RelationshipState.loaded([:a]).state_meta).to include(
        load_state: :loaded, count: 1
      )
      expect { FastJsonapi::RelationshipState.new(:bogus) }.to raise_error(ArgumentError)
    end

    it 'coerces state-advertising objects without changing ordinary arrays' do
      advertised = Class.new do
        def fast_jsonapi_relationship_state
          { state: :partial, pending_ids: ['p-1'] }
        end

        def to_ary
          ['ready-record']
        end
      end.new

      state = FastJsonapi::RelationshipState.coerce(advertised)

      expect(state).to be_a(FastJsonapi::RelationshipState)
      expect(state.state).to eq(:partial)
      expect(state.records).to eq(['ready-record'])
      expect(state.pending_ids).to eq(['p-1'])
      expect(FastJsonapi::RelationshipState.coerce(FastJsonapi::RelationshipState.empty))
        .to be_a(FastJsonapi::RelationshipState)
      expect(FastJsonapi::RelationshipState.coerce([])).to be_nil
    end
  end

  it 'does not serialize an unqueried relationship as a confirmed empty list' do
    material = RelationshipStateMaterial.new(id: 'm-unknown', state: :unknown)
    document = serialize_material(material)
    relationship = relationship_for(document)
    reader = FastJsonapi::RelationshipStateReader.new(document)
    snapshot = reader.read('m-unknown', 'attachments')

    expect(relationship).not_to have_key('data')
    expect(relationship['meta']).to eq(
      'load_state' => 'unknown',
      'backend' => 'attachment-index-not-ready'
    )
    expect(document).not_to have_key('included')
    expect(material.block_calls).to eq(1)
    expect(RelationshipStateAttachment.detail_reads_total).to eq(0)
    expect(snapshot.state).to eq(:unknown)
    expect(snapshot.references).to be_empty
    expect(snapshot.details).to be_empty
  end

  it 'serializes a confirmed empty relationship as an explicit empty array' do
    material = RelationshipStateMaterial.new(id: 'm-empty', state: :empty)
    document = serialize_material(material)
    relationship = relationship_for(document)
    snapshot = FastJsonapi::RelationshipStateReader.new(document).read('m-empty', 'attachments')

    expect(relationship['data']).to eq([])
    expect(relationship['meta']['load_state']).to eq('empty')
    expect(snapshot.state).to eq(:empty)
    expect(snapshot.references).to be_empty
  end

  it 'returns relationship references without reading attachment details when details are not selected' do
    first = RelationshipStateAttachment.new('a-1', 'First', 'First full detail')
    second = RelationshipStateAttachment.new('a-2', 'Second', 'Second full detail')
    material = RelationshipStateMaterial.new(
      id: 'm-loaded', state: :loaded, attachments: [first, second]
    )
    document = serialize_material(material, fields: { material: %i[title attachments] })
    relationship = relationship_for(document)
    snapshot = FastJsonapi::RelationshipStateReader.new(document).read('m-loaded', 'attachments')

    expect(relationship['data']).to eq([
      { 'id' => 'a-1', 'type' => 'attachment' },
      { 'id' => 'a-2', 'type' => 'attachment' }
    ])
    expect(relationship['meta']).to include('load_state' => 'loaded', 'count' => 2)
    expect(document).not_to have_key('included')
    expect(RelationshipStateAttachment.detail_reads_total).to eq(0)
    expect(first.detail_reads).to eq(0)
    expect(second.detail_reads).to eq(0)
    expect(snapshot.state).to eq(:loaded)
    expect(snapshot.references.map(&:id)).to eq(%w[a-1 a-2])
    expect(snapshot.details).to be_empty
  end

  it 'includes only ready details for a partially prepared relationship and preserves pending ids' do
    ready = RelationshipStateAttachment.new('a-ready', 'Ready attachment', 'Ready detail')
    material = RelationshipStateMaterial.new(
      id: 'm-partial',
      state: :partial,
      attachments: [ready],
      pending_ids: ['a-pending']
    )
    document = serialize_material(material, include: [:attachments])
    relationship = relationship_for(document)
    snapshot = FastJsonapi::RelationshipStateReader.new(document).read('m-partial', 'attachments')

    expect(relationship['data']).to eq([
      { 'id' => 'a-ready', 'type' => 'attachment' }
    ])
    expect(relationship['meta']).to include(
      'load_state' => 'partial',
      'ready_count' => 1,
      'pending_count' => 1,
      'pending_ids' => ['a-pending']
    )
    expect(document['included']).to eq([
      {
        'id' => 'a-ready',
        'type' => 'attachment',
        'attributes' => { 'name' => 'Ready attachment', 'detail' => 'Ready detail' }
      }
    ])
    expect(RelationshipStateAttachment.detail_reads_total).to eq(1)
    expect(ready.detail_reads).to eq(1)
    expect(snapshot.state).to eq(:partial)
    expect(snapshot.references.map(&:id)).to eq(['a-ready'])
    expect(snapshot.details.first.dig('attributes', 'detail')).to eq('Ready detail')
    expect(snapshot.meta['pending_ids']).to eq(['a-pending'])
    expect(document['included'].map { |item| item['id'] }).not_to include('a-pending')
  end

  it 'keeps detail reads and output memory proportional to returned attachments in a small selected set' do
    attachments = 4.times.map { |index| RelationshipStateAttachment.new("small-#{index}", "Small #{index}") }
    material = RelationshipStateMaterial.new(
      id: 'm-small', state: :loaded, attachments: attachments
    )
    document = serialize_material(material, include: [:attachments])
    snapshot = FastJsonapi::RelationshipStateReader.new(document).read('m-small', 'attachments')

    expect(document['included'].size).to eq(4)
    expect(document['included'].map { |item| item['id'] }).to eq(attachments.map(&:id))
    expect(RelationshipStateAttachment.detail_reads_total).to eq(4)
    expect(snapshot.details.size).to eq(4)
    expect(snapshot.references.size).to eq(4)
  end

  it 'reads no attachment details for a collection that does not select the relationship include' do
    materials = 20.times.map do |index|
      attachments = [
        RelationshipStateAttachment.new("collection-#{index}-1", "Collection #{index} one"),
        RelationshipStateAttachment.new("collection-#{index}-2", "Collection #{index} two")
      ]
      RelationshipStateMaterial.new(id: "m-#{index}", state: :loaded, attachments: attachments)
    end
    document = RelationshipStateMaterialSerializer.new(materials).serializable_hash.as_json

    expect(document['data'].size).to eq(20)
    expect(document).not_to have_key('included')
    expect(RelationshipStateAttachment.detail_reads_total).to eq(0)
    expect(materials.sum(&:block_calls)).to eq(20)
    expect(document['data'].sum { |resource| resource['relationships']['attachments']['data'].size }).to eq(40)
  end

  it 'uses the parent identifier list without materializing the full attachment association' do
    material = RelationshipStateIdOnlyMaterial.new('m-id-only', %w[a-id-1 a-id-2])
    document = RelationshipStateIdOnlyMaterialSerializer.new(material).serializable_hash.as_json
    relationship = relationship_for(document)

    expect(relationship['data']).to eq([
      { 'id' => 'a-id-1', 'type' => 'attachment' },
      { 'id' => 'a-id-2', 'type' => 'attachment' }
    ])
    expect(material.full_association_calls).to eq(0)
    expect(document).not_to have_key('included')
  end

  it 'reconciles collection documents through the read-side state reader' do
    first = RelationshipStateAttachment.new('collection-a', 'Collection A')
    second = RelationshipStateAttachment.new('collection-b', 'Collection B')
    materials = [
      RelationshipStateMaterial.new(id: 'page-m-1', state: :loaded, attachments: [first]),
      RelationshipStateMaterial.new(id: 'page-m-2', state: :loaded, attachments: [second])
    ]
    serializer = RelationshipStateMaterialSerializer.new(materials, include: [:attachments])
    document = serializer.serializable_hash.as_json
    reader = FastJsonapi::RelationshipStateReader.new(document)

    first_snapshot = reader.read('page-m-1', 'attachments')
    second_snapshot = reader.read('page-m-2', 'attachments')

    expect(first_snapshot.state).to eq(:loaded)
    expect(first_snapshot.details.map { |item| item['id'] }).to eq(['collection-a'])
    expect(second_snapshot.details.map { |item| item['id'] }).to eq(['collection-b'])
  end

  it 'preserves the original direct attachment array usage and legacy JSON shape' do
    attachment = RelationshipStateAttachment.new('direct-a', 'Direct A')
    material = RelationshipStateMaterial.new(
      id: 'm-direct', state: :loaded, attachments: [attachment]
    )
    document = DirectRelationshipStateMaterialSerializer.new(material).serializable_hash.as_json
    relationship = relationship_for(document)
    snapshot = FastJsonapi::RelationshipStateReader.new(document).read('m-direct', 'attachments')

    expect(material.direct_attachments).to eq([attachment])
    expect(relationship).to eq('data' => [{ 'id' => 'direct-a', 'type' => 'attachment' }])
    expect(document).not_to have_key('included')
    expect(RelationshipStateAttachment.detail_reads_total).to eq(0)
    expect(snapshot.state).to eq(:references)
    expect(snapshot.references.map(&:id)).to eq(['direct-a'])
  end
end
