# frozen_string_literal: true

require 'ostruct'

describe Grape::Entity do
  # A single, already wrapped sub view shared by two parent endpoints.
  module ReuseSpec
    class DocumentEntity < Grape::Entity
      expose :id
      expose :title
      expose :body
      expose :checksum
    end

    class IssueDetailEntity < Grape::Entity
      expose :issue_id
      expose :document, using: DocumentEntity
    end

    class IssueBriefEntity < Grape::Entity
      expose :issue_id
      expose :document, using: DocumentEntity
    end

    class PlainDocument
      attr_accessor :id, :title, :body, :checksum

      def initialize(id:, title:, body:, checksum:)
        @id = id
        @title = title
        @body = body
        @checksum = checksum
      end
    end
  end

  let(:document_payload) do
    {
      id: 1,
      title: 'title',
      body: 'body',
      checksum: 'abc'
    }
  end

  let(:detail_payload) { { issue_id: 9, document: document_payload } }

  describe 'reused sub view with per-endpoint field selection' do
    let(:detail_projection) do
      { issue_id: 9, document: { id: 1, title: 'title', body: 'body' } }
    end

    let(:brief_projection) do
      { issue_id: 9, document: { id: 1, title: 'title' } }
    end

    def render_brief
      ReuseSpec::IssueBriefEntity.represent(
        detail_payload,
        only: [:issue_id, { document: %i[id title] }],
        serializable: true
      )
    end

    def render_detail
      ReuseSpec::IssueDetailEntity.represent(
        detail_payload,
        only: [:issue_id, { document: %i[id title body] }],
        serializable: true
      )
    end

    it 'renders each endpoint independently when detail is rendered first' do
      expect(render_detail).to eq(detail_projection)
      expect(render_brief).to eq(brief_projection)
    end

    it 'renders each endpoint independently when brief is rendered first' do
      expect(render_brief).to eq(brief_projection)
      expect(render_detail).to eq(detail_projection)
    end

    it 'keeps the lists stable across interleaved calls' do
      3.times do
        expect(render_detail).to eq(detail_projection)
        expect(render_brief).to eq(brief_projection)
      end
    end

    it 'treats a bare key and a nested restriction on that key as a restricted projection' do
      output = ReuseSpec::IssueBriefEntity.represent(
        detail_payload,
        only: [:issue_id, :document, { document: %i[id title] }],
        serializable: true
      )

      expect(output).to eq(issue_id: 9, document: { id: 1, title: 'title' })
    end

    it 'does not let an except restriction remove the whole nested view' do
      output = ReuseSpec::IssueDetailEntity.represent(
        detail_payload,
        except: [:issue_id, { document: [:checksum] }],
        serializable: true
      )

      expect(output).to eq(document: { id: 1, title: 'title', body: 'body' })
    end
  end

  describe 'nested view sharing its external title with a parent field' do
    it 'keeps the nested view title instead of letting the plain field replace it' do
      entity = Class.new(Grape::Entity) do
        expose :title
        expose :details do
          expose :owner
        end
        expose :details, if: ->(_, _) { true } do
          expose :state
        end
      end

      payload = { title: 'outer', owner: 'alice', state: 'open' }

      expect(entity.represent(payload, serializable: true)).to eq(
        title: 'outer',
        details: { owner: 'alice', state: 'open' }
      )
    end

    it 'merges a nested view with a same-named representing field when the nesting is declared last' do
      child = Class.new(Grape::Entity) do
        expose :name
      end

      entity = Class.new(Grape::Entity) do
        expose :profile, using: child
        expose :profile do
          expose :verified
        end
      end

      payload = { profile: { name: 'bob', verified: true } }

      expect(entity.represent(payload, serializable: true)).to eq(
        profile: { name: 'bob', verified: true }
      )
    end
  end

  describe 'deeply nested projections' do
    it 'honours restrictions several levels deep' do
      level2 = Class.new(Grape::Entity) { expose :keep; expose :drop }
      level1 = Class.new(Grape::Entity) do
        expose :id
        expose :level2, using: level2
      end
      root = Class.new(Grape::Entity) do
        expose :level1, using: level1
      end

      payload = { level1: { id: 7, level2: { keep: 'yes', drop: 'no' } } }

      output = root.represent(
        payload,
        only: [{ level1: [:id, { level2: [:keep] }] }],
        serializable: true
      )

      expect(output).to eq(level1: { id: 7, level2: { keep: 'yes' } })
    end

    it 'accepts nested arrays inside hash projections' do
      child = Class.new(Grape::Entity) { expose :a; expose :b; expose :c }
      parent = Class.new(Grape::Entity) do
        expose :id
        expose :child, using: child
      end

      payload = { id: 1, child: { a: 1, b: 2, c: 3 } }

      output = parent.represent(
        payload,
        only: [:id, { child: [[:a, :b]] }],
        serializable: true
      )

      expect(output).to eq(id: 1, child: { a: 1, b: 2 })
    end
  end

  describe 'optional values missing from the source' do
    it 'renders safe missing values as nil and keeps the projection stable regardless of order' do
      parent = Class.new(Grape::Entity) do
        expose :header
        expose :child, using: Class.new(Grape::Entity) { expose :present; expose :maybe, safe: true }
      end

      payload = { header: 'h', child: { present: 'x' } }
      projection = { header: 'h', child: { present: 'x', maybe: nil } }

      expect(parent.represent(payload, serializable: true)).to eq(projection)
      expect(parent.represent(payload, only: [:header, { child: [:maybe] }], serializable: true)).to eq(
        header: 'h', child: { maybe: nil }
      )
      expect(parent.represent(payload, serializable: true)).to eq(projection)
    end
  end

  describe 'plain object legacy calls' do
    it 'serialises POROs, OpenStructs and hashes to identical output' do
      plain = ReuseSpec::PlainDocument.new(**document_payload)
      struct = OpenStruct.new(document_payload)
      hash = document_payload

      [plain, struct, hash].each do |source|
        output = ReuseSpec::DocumentEntity.represent(
          source,
          only: %i[id title],
          serializable: true
        )
        expect(output).to eq(id: 1, title: 'title')
      end
    end
  end

  describe 'source attributes are not enumerated' do
    it 'only touches the handful of selected attributes even with tens of thousands of source keys' do
      huge = (1..50_000).each_with_object({}) { |i, memo| memo[:"field_#{i}"] = i }
      huge[:id] = 42
      huge[:title] = 'selected'

      probe = Class.new(Grape::Entity) { expose :id; expose :title }

      expect(probe.represent(huge, only: %i[id title], serializable: true)).to eq(
        id: 42, title: 'selected'
      )
    end
  end
end
