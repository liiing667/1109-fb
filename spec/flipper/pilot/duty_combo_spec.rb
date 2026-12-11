require 'flipper/pilot'

RSpec.describe Flipper::Pilot::DutyCombo do
  let(:a) { Flipper::Actor.new("Guide;1") }
  let(:b) { Flipper::Actor.new("Guide;2") }

  it 'normalizes string and object participants to flipper ids' do
    combo = described_class.new("morning", ["Guide;1", a])
    expect(combo.participant_ids).to eq(["Guide;1"])
  end

  it 'removes duplicate and nil participants while preserving order' do
    combo = described_class.new("morning", [a, b, a, nil, b])
    expect(combo.participant_ids).to eq(["Guide;1", "Guide;2"])
  end

  it 'represents an empty roster explicitly' do
    combo = described_class.new("morning", [])
    expect(combo).to be_empty
    expect(combo.size).to eq(0)
    expect(combo.participant_ids).to eq([])
  end

  it 'requires a shift' do
    expect { described_class.new(nil, [a]) }.to raise_error(ArgumentError)
    expect { described_class.new("", [a]) }.to raise_error(ArgumentError)
  end

  it 'knows whether it covers a set of participant ids independent of order' do
    combo = described_class.new("morning", [a, b])
    expect(combo.covers?(["Guide;2", "Guide;1"])).to be(true)
    expect(combo.covers?(["Guide;1"])).to be(true)
    expect(combo.covers?(["Guide;1", "Guide;3"])).to be(false)
    expect(combo.covers?([])).to be(false)
  end

  it 'is equal only for the same shift and participants' do
    expect(described_class.new("morning", [a, b])).to eq(described_class.new("morning", [b, a]))
    expect(described_class.new("morning", [a, b])).not_to eq(described_class.new("evening", [a, b]))
  end
end
