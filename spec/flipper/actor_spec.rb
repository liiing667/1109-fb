RSpec.describe Flipper::Actor do
  it 'initializes with and knows flipper_id' do
    actor = described_class.new("User;235")
    expect(actor.flipper_id).to eq("User;235")
  end

  describe '#initialize' do
    it 'keeps supporting properties passed as bare keywords' do
      actor = described_class.new("User;1", plan: "pro")
      expect(actor.flipper_properties).to eq({ plan: "pro" })
      expect(actor.previous_flipper_ids).to eq([])
    end

    it 'accepts previous_flipper_ids alongside properties' do
      actor = described_class.new("User;1", { plan: "pro" }, previous_flipper_ids: ["card-1"])
      expect(actor.flipper_properties).to eq({ plan: "pro" })
      expect(actor.previous_flipper_ids).to eq(["card-1"])
    end
  end

  describe '#eql?' do
    it 'returns true if same class and flipper_id' do
      actor1 = described_class.new("User;235")
      actor2 = described_class.new("User;235")
      expect(actor1.eql?(actor2)).to be(true)
    end

    it 'returns false if same class but different flipper_id' do
      actor1 = described_class.new("User;235")
      actor2 = described_class.new("User;1")
      expect(actor1.eql?(actor2)).to be(false)
    end

    it 'returns false for different class' do
      actor1 = described_class.new("User;235")
      actor2 = Struct.new(:flipper_id).new("User;235")
      expect(actor1.eql?(actor2)).to be(false)
    end
  end

  describe '#==' do
    it 'returns true if same class and flipper_id' do
      actor1 = described_class.new("User;235")
      actor2 = described_class.new("User;235")
      expect(actor1.==(actor2)).to be(true)
    end

    it 'returns false if same class but different flipper_id' do
      actor1 = described_class.new("User;235")
      actor2 = described_class.new("User;1")
      expect(actor1.==(actor2)).to be(false)
    end

    it 'returns false for different class' do
      actor1 = described_class.new("User;235")
      actor2 = Struct.new(:flipper_id).new("User;235")
      expect(actor1.==(actor2)).to be(false)
    end
  end

  describe '#hash' do
    it 'returns a hash-value based on the flipper id' do
      h = {
        described_class.new("User;123") => true
      }
      expect(h).to have_key(described_class.new("User;123"))
      expect(h).not_to have_key(described_class.new("User;456"))
    end
  end

  describe '#previous_flipper_ids' do
    it 'defaults to empty' do
      expect(described_class.new("User;1").previous_flipper_ids).to eq([])
    end

    it 'returns the identifiers the actor was previously known by' do
      actor = described_class.new("User;2", previous_flipper_ids: ["card-1", "card-9"])
      expect(actor.previous_flipper_ids).to eq(["card-1", "card-9"])
    end

    it 'coerces previous identifiers to strings and drops nils' do
      actor = described_class.new("User;2", previous_flipper_ids: [:"card-1", 7, nil])
      expect(actor.previous_flipper_ids).to eq(["card-1", "7"])
    end

    it 'wraps a single previous identifier' do
      actor = described_class.new("User;2", previous_flipper_ids: "card-1")
      expect(actor.previous_flipper_ids).to eq(["card-1"])
    end
  end

  describe '#flipper_ids' do
    it 'is only the current identifier when there is no history' do
      expect(described_class.new("User;1").flipper_ids).to eq(["User;1"])
    end

    it 'is the current identifier followed by the previous ones without duplicates' do
      actor = described_class.new("User;2", previous_flipper_ids: ["card-1", "User;2", "card-1"])
      expect(actor.flipper_ids).to eq(["User;2", "card-1"])
    end
  end

  describe '#flipper_id=' do
    it 'remembers the outgoing identifier' do
      actor = described_class.new("card-1")
      actor.flipper_id = "User;1"
      expect(actor.flipper_id).to eq("User;1")
      expect(actor.previous_flipper_ids).to eq(["card-1"])
      expect(actor.flipper_ids).to eq(["User;1", "card-1"])
    end

    it 'remembers every change in order without duplicates' do
      actor = described_class.new("card-1")
      actor.flipper_id = "User;1"
      actor.flipper_id = "card-9"
      expect(actor.flipper_ids).to eq(["card-9", "card-1", "User;1"])
    end

    it 'does not record anything when the identifier does not change' do
      actor = described_class.new("card-1")
      actor.flipper_id = "card-1"
      expect(actor.previous_flipper_ids).to eq([])
    end

    it 'forgets a previous identifier when it becomes current again' do
      actor = described_class.new("card-1")
      actor.flipper_id = "User;1"
      actor.flipper_id = "card-1"
      expect(actor.flipper_ids).to eq(["card-1", "User;1"])
    end
  end
end
