require 'flipper/identifier'

RSpec.describe Flipper::Identifier do
  describe '#flipper_id' do
    it 'uses class name and id' do
      class BlahBlah < Struct.new(:id)
        include Flipper::Identifier
      end
      expect(BlahBlah.new(5).flipper_id).to eq('BlahBlah;5')
    end
  end

  describe '#previous_flipper_ids' do
    it 'defaults to no previous identifiers' do
      class PlainIdentifier < Struct.new(:id)
        include Flipper::Identifier
      end
      expect(PlainIdentifier.new(5).previous_flipper_ids).to eq([])
    end

    it 'can be overridden when an identifier changes over time' do
      class ReissuedIdentifier < Struct.new(:id, :former_id)
        include Flipper::Identifier

        def previous_flipper_ids
          ["#{self.class.name};#{former_id}"]
        end
      end
      expect(ReissuedIdentifier.new(5, 4).previous_flipper_ids).to eq(['ReissuedIdentifier;4'])
    end
  end
end
