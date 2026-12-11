require 'securerandom'
require 'flipper/pilot'

RSpec.describe Flipper::Pilot::Service do
  let(:memory_adapter) { Flipper::Adapters::Memory.new }
  let(:logged_adapter) { Flipper::Adapters::OperationLogger.new(memory_adapter) }
  let(:flipper) { Flipper.new(logged_adapter) }
  let(:dispatcher) { Flipper::Pilot::Dispatcher.new }

  subject { described_class.new(flipper: flipper, feature_name: :joint_tour_pilot, dispatcher: dispatcher) }

  let(:morning) { "2026-12-12/morning" }
  let(:evening) { "2026-12-12/evening" }
  let(:guide_a) { Flipper::Actor.new("Guide;1") }
  let(:guide_b) { Flipper::Actor.new("Guide;2") }
  let(:guide_c) { Flipper::Actor.new("Guide;3") }

  def enable_for(*actors)
    actors.each { |actor| flipper.enable_actor :joint_tour_pilot, actor }
  end

  def joint_request(id, shift, participants)
    Flipper::Pilot::TourRequest.new(id: id, kind: :joint, shift: shift, participants: participants)
  end

  def single_request(id, participant)
    Flipper::Pilot::TourRequest.new(id: id, kind: :single, shift: morning, participants: [participant])
  end

  describe 'joint pilot (confirmed duty combos only)' do
    it 'approves and dispatches when the confirmed combo currently qualifies' do
      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      result = subject.process(joint_request("WO-1", morning, [guide_a, guide_b]))

      expect(result).to be_approved
      expect(result).to be_dispatched
      expect(dispatcher.dispatched?("WO-1")).to be(true)
      expect(dispatcher.dispatches.first[:participant_ids]).to match_array(["Guide;1", "Guide;2"])
    end

    it 'rejects a combo that was never confirmed even if both actors qualify' do
      enable_for(guide_a, guide_b)

      result = subject.process(joint_request("WO-2", morning, [guide_a, guide_b]))

      expect(result).to be_rejected
      expect(result.reason).to eq(:no_confirmed_combo)
      expect(dispatcher.dispatched?("WO-2")).to be(false)
    end

    it 'rejects when one participant no longer qualifies at execution time' do
      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      # The page may still show both as eligible, but the live flag has
      # revoked guide_b (e.g. replaced by a person from another shift).
      flipper.disable_actor :joint_tour_pilot, guide_b
      flipper.enable_actor :joint_tour_pilot, guide_c

      result = subject.process(joint_request("WO-3", morning, [guide_a, guide_b]))

      expect(result).to be_rejected
      expect(result.reason).to eq(:participant_revoked)
      expect(dispatcher.dispatches.first).to be_nil
    end

    it 'does not reuse a roster copied from an old application version' do
      # The old application version lists a+b, but the currently confirmed
      # combo for the shift is a+c.
      subject.confirm_combo(morning, [guide_a, guide_c])
      enable_for(guide_a, guide_b, guide_c)

      result = subject.process(joint_request("WO-4", morning, [guide_a, guide_b]))

      expect(result).to be_rejected
      expect(result.reason).to eq(:no_confirmed_combo)
      expect(dispatcher.dispatched?("WO-4")).to be(false)
    end

    it 'only matches a combo confirmed for the effective shift' do
      subject.confirm_combo(evening, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      result = subject.process(joint_request("WO-5", morning, [guide_a, guide_b]))

      expect(result).to be_rejected
      expect(result.reason).to eq(:no_confirmed_combo)
      expect(result.checked_shift).to eq(morning)
    end
  end

  describe 'ordinary single-person flow' do
    it 'still assigns tasks through the original single-actor path when eligible' do
      enable_for(guide_a)

      result = subject.process(single_request("WO-6", guide_a))

      expect(result).to be_approved
      expect(result).to be_dispatched
      expect(result.checked_participant_ids).to eq(["Guide;1"])
    end

    it 'rejects a single task for an ineligible actor without dispatching' do
      result = subject.process(single_request("WO-7", guide_a))

      expect(result).to be_rejected
      expect(result.reason).to eq(:single_actor_disabled)
      expect(dispatcher.dispatched?("WO-7")).to be(false)
    end
  end

  describe 'in-combo duplicates and empty rosters' do
    it 'collapses duplicate participants into one effective participant' do
      combo = subject.confirm_combo(morning, [guide_a, guide_a, guide_b])

      expect(combo.participant_ids).to eq(["Guide;1", "Guide;2"])
      expect(combo.size).to eq(2)
    end

    it 'rejects a joint request backed by an empty roster' do
      subject.confirm_combo(morning, [])

      result = subject.process(joint_request("WO-8", morning, []))

      expect(result).to be_rejected
      expect(result.reason).to eq(:empty_roster)
      expect(dispatcher.dispatched?("WO-8")).to be(false)
    end

    it 'treats an unknown shift as having an empty roster' do
      result = subject.process(joint_request("WO-9", morning, [guide_a]))

      expect(result).to be_rejected
      expect(result.reason).to eq(:no_confirmed_combo)
    end
  end

  describe 'revocation while an application window is open' do
    it 're-evaluates new requests against the remaining combos' do
      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      # An operation window is already open and would approve the old combo.
      window = -> { subject.process(joint_request(SecureRandom.uuid, morning, [guide_a, guide_b])) }
      expect(window.call).to be_approved

      # One qualification is revoked after the window opened.
      subject.revoke_combo(morning, [guide_a, guide_b])
      flipper.disable_actor :joint_tour_pilot, guide_b

      later = subject.process(joint_request("WO-10", morning, [guide_a, guide_b]))
      expect(later).to be_rejected
      expect(later.reason).to eq(:no_confirmed_combo)
      expect(dispatcher.dispatched?("WO-10")).to be(false)
    end
  end

  describe 'already processed work orders' do
    it 'does not process or dispatch the same work order twice' do
      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      request = joint_request("WO-11", morning, [guide_a, guide_b])
      first = subject.process(request)
      second = subject.process(joint_request("WO-11", morning, [guide_a, guide_b]))

      expect(second).to be(first)
      expect(dispatcher.dispatches.count { |d| d[:id] == "WO-11" }).to eq(1)
      expect(subject.processed?("WO-11")).to be(true)
    end

    it 'keeps a rejected decision without ever dispatching it later' do
      rejected = subject.process(joint_request("WO-12", morning, [guide_a, guide_b]))
      expect(rejected).to be_rejected

      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      again = subject.process(joint_request("WO-12", morning, [guide_a, guide_b]))
      expect(again).to be(rejected)
      expect(dispatcher.dispatched?("WO-12")).to be(false)
    end
  end

  describe 'traceability and read cost' do
    it 'records the effective participants and shift on every decision' do
      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)

      result = subject.process(joint_request("WO-13", morning, [guide_b, guide_a]))

      expect(result.checked_shift).to eq(morning)
      expect(result.checked_participant_ids).to match_array(["Guide;1", "Guide;2"])
    end

    it 'evaluates every participant while keeping a single adapter get' do
      subject.confirm_combo(morning, [guide_a, guide_b])
      enable_for(guide_a, guide_b)
      logged_adapter.reset

      subject.process(joint_request("WO-14", morning, [guide_a, guide_b]))

      # The joint check walks every participant (work grows with the roster),
      # but shares one gate-values read for the whole combination.
      expect(logged_adapter.count(:get)).to eq(1)
    end

    it 'keeps the common single-person path at one adapter get' do
      enable_for(guide_a)
      logged_adapter.reset

      subject.process(single_request("WO-15", guide_a))

      expect(logged_adapter.count(:get)).to eq(1)
    end

    it 'evaluates the group gate once per actual participant on a joint check' do
      evaluations = []
      Flipper.register(:on_duty) do |actor|
        evaluations << actor.flipper_id
        true
      end
      flipper.enable_group :joint_tour_pilot, :on_duty
      subject.confirm_combo(morning, [guide_a, guide_b])

      subject.process(joint_request("WO-16", morning, [guide_a, guide_b]))

      # Work scales with the number of real participants...
      expect(evaluations.sort).to eq(["Guide;1", "Guide;2"])
      # ...while the stored gate values are still read once.
      expect(logged_adapter.count(:get)).to eq(1)
    end
  end
end
