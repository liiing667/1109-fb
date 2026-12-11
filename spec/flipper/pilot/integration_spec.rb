require 'flipper/pilot'

RSpec.describe 'joint pilot through the real Flipper entry points' do
  let(:flipper) { Flipper.new(Flipper::Adapters::Memory.new) }

  let(:guide_a) { Flipper::Actor.new("Guide;1") }
  let(:guide_b) { Flipper::Actor.new("Guide;2") }

  it 'requires every participant to qualify for the joint check' do
    flipper.enable_actor :joint_tour_pilot, guide_a

    # OR semantics (default): one qualifying participant is enough.
    expect(flipper.enabled?(:joint_tour_pilot, guide_a, guide_b)).to be(true)

    # AND semantics (joint): every participant must currently qualify.
    expect(flipper.enabled?(:joint_tour_pilot, guide_a, guide_b, all_actors: true)).to be(false)

    flipper.enable_actor :joint_tour_pilot, guide_b
    expect(flipper.enabled?(:joint_tour_pilot, guide_a, guide_b, all_actors: true)).to be(true)
  end

  it 'keeps the single-actor path unchanged without the keyword' do
    flipper.enable_actor :joint_tour_pilot, guide_a

    expect(flipper.enabled?(:joint_tour_pilot, guide_a)).to be(true)
    expect(flipper.enabled?(:joint_tour_pilot, guide_b)).to be(false)
  end

  it 'honors a boolean gate for the whole combination in either mode' do
    flipper.enable :joint_tour_pilot

    expect(flipper.enabled?(:joint_tour_pilot, guide_a, guide_b, all_actors: true)).to be(true)
  end
end
