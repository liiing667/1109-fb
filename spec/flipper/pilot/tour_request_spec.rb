require 'flipper/pilot'

RSpec.describe Flipper::Pilot::TourRequest do
  it 'validates the kind and id' do
    expect {
      described_class.new(id: "", kind: :joint, shift: "morning")
    }.to raise_error(ArgumentError)
    expect {
      described_class.new(id: "1", kind: :bogus, shift: "morning")
    }.to raise_error(ArgumentError)
  end

  it 'records a traceable decision' do
    request = described_class.new(id: "1", kind: :joint, shift: "morning",
                                  participants: ["Guide;1", "Guide;2"])
    request.decide(:rejected, reason: :participant_revoked,
                   participant_ids: ["Guide;1", "Guide;2"], shift: "morning")

    expect(request).to be_rejected
    expect(request.checked_shift).to eq("morning")
    expect(request.checked_participant_ids).to eq(["Guide;1", "Guide;2"])
  end

  it 'only allows approved requests to be dispatched' do
    rejected = described_class.new(id: "1", kind: :single, shift: "morning")
    rejected.decide(:rejected, reason: :nope, participant_ids: [], shift: "morning")

    expect { rejected.mark_dispatched! }.to raise_error(RuntimeError)
  end
end

RSpec.describe Flipper::Pilot::Dispatcher do
  let(:dispatcher) { described_class.new }

  def approved_request(id)
    request = Flipper::Pilot::TourRequest.new(id: id, kind: :joint, shift: "morning",
                                              participants: ["Guide;1"])
    request.decide(:approved, reason: :ok, participant_ids: ["Guide;1"], shift: "morning")
  end

  it 'dispatches an approved request once' do
    request = approved_request("WO-1")
    record = dispatcher.dispatch(request)

    expect(record[:id]).to eq("WO-1")
    expect(request).to be_dispatched
    expect(dispatcher).to be_dispatched("WO-1")

    expect(dispatcher.dispatch(request)).to be_nil
    expect(dispatcher.dispatches.size).to eq(1)
  end
end
