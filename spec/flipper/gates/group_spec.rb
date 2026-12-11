RSpec.describe Flipper::Gates::Group do
  let(:feature_name) { :search }

  subject do
    described_class.new
  end

  def context(set)
    Flipper::FeatureCheckContext.new(
      feature_name: feature_name,
      values: Flipper::GateValues.new(groups: set),
      actors: [Flipper::Types::Actor.new(Flipper::Actor.new('5'))]
    )
  end

  def joint_context(set, actors)
    Flipper::FeatureCheckContext.new(
      feature_name: feature_name,
      values: Flipper::GateValues.new(groups: set),
      actors: actors,
      all_actors: true
    )
  end

  def type_actor(id)
    Flipper::Types::Actor.new(Flipper::Actor.new(id))
  end

  describe '#open?' do
    context 'with all_actors (joint/AND check)' do
      before do
        Flipper.register(:morning_staff) { |actor| actor.flipper_id != 'User;3' }
      end

      it 'is open when every actor matches an enabled group' do
        actors = [type_actor('User;1'), type_actor('User;2')]
        expect(subject.open?(joint_context(Set[:morning_staff], actors))).to be(true)
      end

      it 'is closed when one actor no longer matches (qualification revoked)' do
        actors = [type_actor('User;1'), type_actor('User;3')]
        expect(subject.open?(joint_context(Set[:morning_staff], actors))).to be(false)
      end

      it 'is closed for an empty actor list' do
        expect(subject.open?(joint_context(Set[:morning_staff], []))).to be(false)
      end
    end

    context 'with a group in adapter, but not registered' do
      before do
        Flipper.register(:staff) { |actor| true }
      end

      it 'ignores group' do
        expect(subject.open?(context(Set[:newbs, :staff]))).to be(true)
      end
    end

    context 'thing that does not respond to method in group block' do
      before do
        Flipper.register(:stinkers, &:stinker?)
      end

      it 'raises error' do
        expect do
          subject.open?(context(Set[:stinkers]))
        end.to raise_error(NoMethodError)
      end
    end
  end

  describe '#wrap' do
    it 'returns group instance for symbol' do
      group = Flipper.register(:admins) {}
      expect(subject.wrap(:admins)).to eq(group)
    end

    it 'returns group instance for group instance' do
      group = Flipper.register(:admins) {}
      expect(subject.wrap(group)).to eq(group)
    end
  end

  describe '#protects?' do
    it 'returns true for group' do
      group = Flipper.register(:admins) {}
      expect(subject.protects?(group)).to be(true)
    end

    it 'returns true for symbol' do
      expect(subject.protects?(:admins)).to be(true)
    end
  end
end
