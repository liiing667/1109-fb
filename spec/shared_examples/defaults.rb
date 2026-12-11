require 'active_support/testing/deprecation'

shared_examples_for "a class accepting attribute defaults" do |klass|
  include ActiveSupport::Testing::Deprecation

  subject do
    Class.new(klass) do
      attribute :static_string, :string, :default => "static string".freeze
      attribute :dynamic_string, :string, :default => proc { "dynamic string" }
      attribute :referential_string, :string, :default => proc { value }
      attribute :number, :integer, :default => "10".freeze
      attribute :computed, :default => proc { compute }

      def value
        "value"
      end

    end.new
  end

  it 'can have static defaults' do
    expect(subject.static_string).to eq("static string")
  end

  it 'can have dynamic defaults' do
    expect(subject.dynamic_string).to eq("dynamic string")
  end

  it 'can have defaults refering to instance methods' do
    expect(subject.referential_string).to eq("value")
  end

  it 'typecasts defaults' do
    expect(subject.number).to eq(10)
  end

  it 'computes defaults lazily' do
    expect(subject).to receive(:compute).and_return("computed")
    expect(subject.computed).to eq("computed")
  end

  it 'does not compute defaults more than once' do
    expect(subject).to receive(:compute).exactly(:once).and_return(nil)
    subject.computed
    subject.computed
  end

  it 'does not compute defaults when overriden' do
    subject.computed = 'not computed'
    expect(subject.computed).to eq('not computed')
  end

  it 'does not use defaults when overriden' do
    subject.static_string = "my string"
    expect(subject.static_string).to eq("my string")
  end

  it 'does not use defaults when overriden with nil' do
    subject.static_string = nil
    expect(subject.static_string).to eq(nil)
  end

  context 'with dependent defaults' do

    subject do
      Class.new(klass) do
        attribute :source, :string
        attribute :shift, :string
        attribute :reply_date, :string, :default => proc { "reply for #{source}" }
        attribute :summary, :string, :default => proc { "summary: #{reply_date}" }
        attribute :declared, :string, :default => proc { "computed #{@computed_counter = @computed_counter.to_i + 1}" }, :depends_on => [:source]
        attribute :independent, :string, :default => proc { "independent #{@independent_counter = @independent_counter.to_i + 1}" }
      end.new
    end

    it 'recomputes a default when an attribute it has read changes' do
      expect(subject.reply_date).to eq('reply for ')
      subject.source = 'web'
      expect(subject.reply_date).to eq('reply for web')
    end

    it 'recomputes a default when a dependency declared via :depends_on changes' do
      expect(subject.declared).to eq('computed 1')
      subject.source = 'web'
      expect(subject.declared).to eq('computed 2')
    end

    it 'recomputes defaults that depend on other defaults' do
      expect(subject.summary).to eq('summary: reply for ')
      subject.source = 'web'
      expect(subject.summary).to eq('summary: reply for web')
    end

    it 'does not recompute defaults that do not depend on the changed attribute' do
      expect(subject.independent).to eq('independent 1')
      subject.source = 'web'
      expect(subject.independent).to eq('independent 1')
    end

    it 'does not overwrite an explicitly assigned value when a dependency changes' do
      expect(subject.reply_date).to eq('reply for ')
      subject.reply_date = 'manual'
      subject.source = 'web'
      expect(subject.reply_date).to eq('manual')
    end

    it 'does not overwrite an explicitly assigned value when a declared dependency changes' do
      expect(subject.declared).to eq('computed 1')
      subject.declared = 'manual'
      subject.source = 'web'
      expect(subject.declared).to eq('manual')
    end

    it 'does not bring back the default when the attribute was explicitly cleared' do
      expect(subject.reply_date).to eq('reply for ')
      subject.reply_date = nil
      subject.source = 'web'
      expect(subject.reply_date).to be_nil
    end

    it 'distinguishes an explicitly cleared attribute from one that was never assigned' do
      subject.reply_date = nil
      expect(subject.reply_date).to be_nil
      expect(subject.summary).to eq('summary: reply for ')
    end

    it 'keeps assigned values when other attributes are assigned afterwards' do
      subject.reply_date = 'manual'
      subject.assign_attributes(:source => 'web', :shift => 'night')
      expect(subject.reply_date).to eq('manual')
    end

    it 'evaluates defaults in the current time zone' do
      klass = Class.new(ActiveType::Object) do
        attribute :zone_name, :string
        attribute :today, :date, :default => proc { Date.current }
      end

      Time.use_zone('Hawaii') do
        record = klass.new
        expect(record.today).to eq(Date.current)
        record.zone_name = 'changed'
        expect(record.today).to eq(Date.current)
      end
    end

  end

  context 'deprecation for default option' do
    def deprecations_for
      _result, messages = collect_deprecations(ActiveType.deprecator) do
        yield
      end
      messages
    end

    it 'shows a deprecation warning when passing a non-frozen object' do
      messages = deprecations_for do
        Class.new(klass) do
          attribute :static_string, :string, default: "static string"
        end
      end

      expect(messages.size).to eq(1)
      expect(messages.first).to include('Passing a non-frozen object as a default is deprecated.')
    end

    it 'shows no deprecation warning when passing a frozen object' do
      messages = deprecations_for do
        Class.new(klass) do
          attribute :static_string, :string, default: "static string".freeze
        end
      end

      expect(messages.size).to eq(0)
    end

    it 'shows no deprecation warning when passing a proc' do
      messages = deprecations_for do
        Class.new(klass) do
          attribute :static_string, :string, default: -> { 'string' }
        end
      end

      expect(messages.size).to eq(0)
    end

    it 'reports the call location' do
      messages = deprecations_for do
        Class.new(klass) do
          attribute :static_string, :string, default: "static string"
        end
      end

      expect(messages.first).to include(__FILE__)
    end
  end
end
