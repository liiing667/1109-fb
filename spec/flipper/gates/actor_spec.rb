RSpec.describe Flipper::Gates::Actor do
  let(:feature_name) { :search }

  subject do
    described_class.new
  end

  def context(enabled_actor_ids, actors = nil)
    Flipper::FeatureCheckContext.new(
      feature_name: feature_name,
      values: Flipper::GateValues.new(actors: enabled_actor_ids),
      actors: Array(actors)
    )
  end

  describe '#open?' do
    it 'returns false when no actors are passed in' do
      expect(subject.open?(context(Set['User;1'], nil))).to be(false)
    end

    it 'returns false when no actors are enabled' do
      actor = Flipper::Types::Actor.new(Flipper::Actor.new('User;1'))
      expect(subject.open?(context(Set.new, actor))).to be(false)
    end

    it 'returns true when any passed in actor is enabled' do
      actors = [
        Flipper::Types::Actor.new(Flipper::Actor.new('User;1')),
        Flipper::Types::Actor.new(Flipper::Actor.new('User;2')),
      ]
      expect(subject.open?(context(Set['User;2'], actors))).to be(true)
    end

    it 'returns false when none of the passed in actors are enabled' do
      actor = Flipper::Types::Actor.new(Flipper::Actor.new('User;1'))
      expect(subject.open?(context(Set['User;2'], actor))).to be(false)
    end

    context 'with all_actors (joint/AND check)' do
      let(:actors) do
        [
          Flipper::Types::Actor.new(Flipper::Actor.new('User;1')),
          Flipper::Types::Actor.new(Flipper::Actor.new('User;2')),
        ]
      end

      def joint_context(enabled_actor_ids, actors)
        Flipper::FeatureCheckContext.new(
          feature_name: feature_name,
          values: Flipper::GateValues.new(actors: enabled_actor_ids),
          actors: Array(actors),
          all_actors: true
        )
      end

      it 'returns true only when every actor is enabled' do
        expect(subject.open?(joint_context(Set['User;1', 'User;2'], actors))).to be(true)
      end

      it 'returns false when only one actor is enabled' do
        expect(subject.open?(joint_context(Set['User;1'], actors))).to be(false)
      end

      it 'returns false for an empty enabled set' do
        expect(subject.open?(joint_context(Set.new, actors))).to be(false)
      end

      it 'keeps single-actor behavior identical to the any path' do
        actor = actors.first
        expect(subject.open?(joint_context(Set['User;1'], actor))).to be(true)
        expect(subject.open?(joint_context(Set['User;2'], actor))).to be(false)
      end

      it 'evaluates each distinct participant rather than counting duplicates' do
        duplicated = [
          Flipper::Types::Actor.new(Flipper::Actor.new('User;1')),
          Flipper::Types::Actor.new(Flipper::Actor.new('User;1')),
        ]
        expect(subject.open?(joint_context(Set['User;1'], duplicated))).to be(true)
      end
    end
  end
end
