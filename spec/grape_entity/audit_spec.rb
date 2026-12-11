# frozen_string_literal: true

require 'date'

describe Grape::Entity do
  describe 'audited representations' do
    let(:cached_date) { Date.new(2024, 3, 1) }

    let(:item_entity) do
      Class.new(Grape::Entity) do
        expose(:name) { |object, _options| object[:name] }
        expose(
          :value,
          fallback: Grape::Entity::Audit::Cached.new('cached', source: :cache, updated_at: Date.new(2024, 3, 1))
        ) do |object, _options|
          raise 'source unavailable' if object[:value].nil?

          object[:value]
        end
      end
    end

    let(:collection_entity) do
      child = item_entity
      Class.new(Grape::Entity) do
        expose :items, using: child
      end
    end

    let(:payload) do
      {
        items: [
          { name: 'first', value: nil },
          { name: 'second', value: 'fresh' }
        ]
      }
    end

    it 'uses indexed nested paths and keeps a fallback scoped to one entry' do
      response = collection_entity.represent_with_audit(payload)

      expect(response.data).to eq(
        items: [
          { name: 'first', value: 'cached' },
          { name: 'second', value: 'fresh' }
        ]
      )
      expect(response.diagnostics.size).to eq(1)

      diagnostic = response.diagnostics.first
      expect(diagnostic.path).to eq([:items, 0, :value])
      expect(diagnostic.source_path).to eq([:items, 0, :value])
      expect(diagnostic.fallback?).to be(true)
      expect(diagnostic.source).to eq(:cache)
      expect(diagnostic.updated_at).to eq(cached_date)
      expect(response.fallbacks).to eq([diagnostic])
      expect(response.errors).to eq([])
    end

    it 'does not mark later entries as stale' do
      response = collection_entity.represent_with_audit(payload, serializable: true)

      expect(response.data[:items].last[:value]).to eq('fresh')
      expect(response.diagnostics.map(&:path)).not_to include([:items, 1, :value])
    end

    it 'keeps the original whole-failure format when no fallback is declared' do
      entity = Class.new(Grape::Entity) do
        expose(:explode) { |_object, _options| raise ArgumentError, 'boom' }
        expose(:after) { |_object, _options| 'after' }
      end

      expect do
        entity.represent({}, serializable: true)
      end.to raise_error(ArgumentError, 'boom')
    end

    it 'continues siblings in audit mode when one field has no fallback' do
      entity = Class.new(Grape::Entity) do
        expose(:explode) { |_object, _options| raise ArgumentError, 'boom' }
        expose(:after) { |_object, _options| 'after' }
      end

      response = entity.represent_with_audit({}, serializable: true)

      expect(response.data).to eq(after: 'after')
      expect(response.diagnostics.size).to eq(1)
      expect(response.diagnostics.first.path).to eq([:explode])
      expect(response.diagnostics.first.error).to eq(
        class: 'ArgumentError',
        message: 'boom'
      )
      expect(response.errors.size).to eq(1)
    end

    it 'keeps an audited error attached to its own array entry' do
      child = Class.new(Grape::Entity) do
        expose(:name) { |object, _options| object[:name] }
        expose(:path) { |_object, options| options[:attr_path].join('/') }
        expose(:value) do |object, _options|
          raise 'missing' if object[:value].nil?

          object[:value]
        end
      end
      parent = Class.new(Grape::Entity) do
        expose :items, using: child
      end

      response = parent.represent_with_audit(
        {
          items: [
            { name: 'first', value: nil },
            { name: 'second', value: 'fresh' }
          ]
        },
        serializable: true
      )

      expect(response.data).to eq(
        items: [
          { name: 'first', path: 'items/0/path' },
          { name: 'second', path: 'items/1/path', value: 'fresh' }
        ]
      )
      expect(response.diagnostics.map(&:path)).to eq([[:items, 0, :value]])
      expect(response.diagnostics.first.error).to eq(class: 'RuntimeError', message: 'missing')
    end

    it 'keeps auditing the parent when a nested view fails' do
      child = Class.new(Grape::Entity) do
        expose(:boom) { |_object, _options| raise 'nested boom' }
      end
      parent = Class.new(Grape::Entity) do
        expose :child, using: child
        expose(:after) { |_object, _options| 'after' }
      end

      response = parent.represent_with_audit({ child: {} }, serializable: true)

      expect(response.data).to eq(after: 'after')
      expect(response.diagnostics.map(&:path)).to eq([[:child, :boom]])
      expect(response.errors.size).to eq(1)
    end

    it 'restores the path after an exception so a later sibling is correct' do
      entity = Class.new(Grape::Entity) do
        expose(:explode) { |object, _options| raise 'boom' if object[:explode] }
        expose(:after) { |_object, options| options[:attr_path].join('/') }
      end

      options = { serializable: true }

      expect do
        entity.represent({ explode: true }, options)
      end.to raise_error(RuntimeError, 'boom')

      expect(options).not_to have_key(:attr_path)
      expect(entity.represent({ explode: false }, options)).to eq(
        explode: nil,
        after: 'after'
      )
    end

    it 'keeps aliases auditable when two fields share one output name' do
      entity = Class.new(Grape::Entity) do
        expose(:first, as: :value) { |object, _options| object[:first] }
        expose(:second, as: :value) { |object, _options| object[:second] }
      end

      response = entity.represent_with_audit(
        { first: 'one', second: 'two' },
        serializable: true,
        audit_retain_all: true
      )

      expect(response.data).to eq(value: 'two')
      expect(response.diagnostics.map(&:path)).to eq([[:value], [:value]])
      expect(response.diagnostics.map(&:source_path)).to eq([[:first], [:second]])
      expect(response.diagnostics.map(&:attribute)).to eq(%i[first second])
    end

    it 'retains successful field provenance only when a full audit is requested' do
      entity = Class.new(Grape::Entity) do
        expose(:name, source: :directory, freshness: ->(_object, _options) { Date.new(2023, 1, 2) })
      end

      concise = entity.represent_with_audit({ name: 'value' }, serializable: true)
      full = entity.represent_with_audit(
        { name: 'value' },
        serializable: true,
        audit_retain_all: true
      )

      expect(concise.diagnostics).to eq([])
      expect(full.diagnostics.size).to eq(1)
      expect(full.diagnostics.first.path).to eq([:name])
      expect(full.diagnostics.first.source).to eq(:directory)
      expect(full.diagnostics.first.updated_at).to eq(Date.new(2023, 1, 2))
      expect(full.diagnostics.first.fallback?).to be(false)
    end

    it 'does not share path state between concurrent representations' do
      alpha = Class.new(Grape::Entity) do
        expose(:alpha) { |_object, options| options[:attr_path].join('/') }
      end
      beta = Class.new(Grape::Entity) do
        expose(:beta) { |_object, options| options[:attr_path].join('/') }
      end
      options = { serializable: true }
      results = {}
      threads = [
        Thread.new { results[:alpha] = alpha.represent({}, options) },
        Thread.new { results[:beta] = beta.represent({}, options) }
      ]
      threads.each(&:join)

      expect(results[:alpha]).to eq(alpha: 'alpha')
      expect(results[:beta]).to eq(beta: 'beta')
    end

    it 'indexes array entries by default and can opt out' do
      entity = Class.new(Grape::Entity) do
        expose(:name) { |_object, options| options[:attr_path].join('/') }
      end
      parent = Class.new(Grape::Entity) do
        expose :items, using: entity
      end

      indexed = parent.represent(
        { items: [{ name: 'a' }, { name: 'b' }] },
        serializable: true
      )
      plain = parent.represent(
        { items: [{ name: 'a' }, { name: 'b' }] },
        serializable: true,
        attr_path_indices: false
      )

      expect(plain).to eq(items: [{ name: 'items/name' }, { name: 'items/name' }])
      expect(indexed).to eq(items: [{ name: 'items/0/name' }, { name: 'items/1/name' }])
    end

    it 'keeps the entry index when serialization is deferred' do
      entity = Class.new(Grape::Entity) do
        expose(:name) { |_object, options| options[:attr_path].join('/') }
      end

      entities = entity.represent([{}, {}])

      expect(entities.map(&:serializable_hash)).to eq(
        [{ name: '0/name' }, { name: '1/name' }]
      )
    end

    it 'uses the evaluated alias in the path' do
      entity = Class.new(Grape::Entity) do
        expose(:name, as: ->(object, _options) { object[:alias] }) do |_object, options|
          options[:attr_path].join('/')
        end
      end

      expect(
        entity.represent({ name: 'value', alias: :display }, serializable: true)
      ).to eq(display: 'display')
    end
  end
end
