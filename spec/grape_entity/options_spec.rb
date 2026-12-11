# frozen_string_literal: true

describe Grape::Entity::Options do
  module EntitySpec
    class Crystalline
      attr_accessor :prop1, :prop2, :prop3

      def initialize
        @prop1 = 'value1'
        @prop2 = 'value2'
        @prop3 = 'value3'
      end
    end

    class CrystallineEntity < Grape::Entity
      expose :prop1, if: ->(_, options) { options.fetch(:signal) }
      expose :prop2, if: ->(_, options) { options.fetch(:beam, 'destructive') == 'destructive' }
    end
  end

  context '#fetch' do
    it 'without passing in a required option raises KeyError' do
      expect { EntitySpec::CrystallineEntity.represent(EntitySpec::Crystalline.new).as_json }.to raise_error KeyError
    end

    it 'passing in a required option will expose the values' do
      crystalline_entity = EntitySpec::CrystallineEntity.represent(EntitySpec::Crystalline.new, signal: true)
      expect(crystalline_entity.as_json).to eq(prop1: 'value1', prop2: 'value2')
    end

    it 'with an option that is not default will not expose that value' do
      crystalline_entity = EntitySpec::CrystallineEntity.represent(EntitySpec::Crystalline.new, signal: true, beam: 'intermittent')
      expect(crystalline_entity.as_json).to eq(prop1: 'value1')
    end
  end

  context '#dig', skip: !{}.respond_to?(:dig) do
    let(:model_class) do
      Class.new do
        attr_accessor :prop1

        def initialize
          @prop1 = 'value1'
        end
      end
    end

    let(:entity_class) do
      Class.new(Grape::Entity) do
        expose :prop1, if: ->(_, options) { options.dig(:first, :second) == :nested }
      end
    end

    it 'without passing in a expected option hide the value' do
      entity = entity_class.represent(model_class.new, first: { invalid: :nested })
      expect(entity.as_json).to eq({})
    end

    it 'passing in a expected option will expose the values' do
      entity = entity_class.represent(model_class.new, first: { second: :nested })
      expect(entity.as_json).to eq(prop1: 'value1')
    end
  end

  context 'field selection' do
    it 'treats a bare key together with a nested restriction as restricted' do
      options = described_class.new(only: [:user, { user: [:name] }])

      expect(options.should_return_key?(:user)).to be(true)
      expect(options.only_fields(:user)).to eq(name: true)
    end

    it 'falls back to no restriction when the key has no nested specification' do
      options = described_class.new(only: [:id, { user: [:name] }])

      expect(options.should_return_key?(:id)).to be(true)
      expect(options.only_fields(:other)).to be_nil
    end

    it 'does not treat a nested except restriction as excluding the key itself' do
      options = described_class.new(except: [{ user: [:email] }])

      expect(options.should_return_key?(:user)).to be(true)
      expect(options.except_fields(:user)).to eq(email: true)
      expect(options.should_return_key?(:email)).to be(false)
    end

    it 'excludes a key that is listed without a nested restriction' do
      options = described_class.new(except: [:secret, { user: [:email] }])

      expect(options.should_return_key?(:secret)).to be(false)
      expect(options.should_return_key?(:user)).to be(true)
    end

    it 'builds restrictions more than one level deep' do
      options = described_class.new(
        only: [{ level1: [:id, { level2: [:keep] }] }]
      )

      level1 = options.only_fields(:level1)
      expect(level1).to eq(id: true, level2: { keep: true })

      level2 = described_class.new(only: level1[:level2]).only_fields
      expect(level2).to eq(keep: true)
    end

    it 'handles arrays nested inside hash restrictions' do
      options = described_class.new(only: [{ user: [[:name, :email]] }])

      expect(options.only_fields(:user)).to eq(name: true, email: true)
    end

    it 'merges several restrictions for the same key' do
      options = described_class.new(
        only: [{ user: [:name] }, { user: [:email] }]
      )

      expect(options.only_fields(:user)).to eq(name: true, email: true)
    end

    it 'keeps separate instances isolated from each other' do
      detailed = described_class.new(only: [{ document: %i[id title body] }])
      brief = described_class.new(only: [{ document: %i[id title] }])

      expect(detailed.only_fields(:document)).to eq(id: true, title: true, body: true)
      expect(brief.only_fields(:document)).to eq(id: true, title: true)
      expect(detailed.only_fields(:document)).to eq(id: true, title: true, body: true)
    end

    it 'restores the attr path stack even when the block raises' do
      options = described_class.new({})

      expect do
        options.with_attr_path(:document) do
          options.with_attr_path(:title) do
            raise 'boom'
          end
        end
      end.to raise_error('boom')

      expect(options.opts_hash[:attr_path]).to eq([])
    end
  end
end
