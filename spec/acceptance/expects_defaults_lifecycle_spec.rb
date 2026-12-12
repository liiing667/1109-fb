require 'spec_helper'
require 'stringio'

# rubocop:disable Metrics/BlockLength
RSpec.describe 'expects defaults lifecycle' do
  # The action under test: its `:token` expected key carries a default
  # that is only meant to serve this action's own run.
  class UsesTokenWithDefault
    extend LightService::Action

    expects :token, :default => 'fallback-token'
    promises :header

    executed do |ctx|
      ctx.header = "Bearer #{ctx.token}"
    end
  end

  class DeliversToken
    extend LightService::Action

    promises :token

    executed do |ctx|
      ctx.token = 'from-previous-step'
    end
  end

  class DeliversNothing
    extend LightService::Action

    executed do |ctx|
      ctx[:delivered] = false
    end
  end

  def build_organizer(*actions)
    Class.new do
      extend LightService::Organizer

      define_singleton_method(:call) do |data = {}|
        with(data).reduce(actions)
      end
    end
  end

  context 'when a value is explicitly provided' do
    it 'never lets the default overwrite it' do
      result = UsesTokenWithDefault.execute(:token => 'explicit-token')

      expect(result[:token]).to eq('explicit-token')
      expect(result.header).to eq('Bearer explicit-token')
    end

    it 'treats an explicitly empty (nil) value as provided' do
      result = UsesTokenWithDefault.execute(:token => nil)

      expect(result).to have_key(:token)
      expect(result[:token]).to be_nil
      expect(result.header).to eq('Bearer ')
    end

    it 'treats an explicitly false value as provided' do
      flagged_action = Class.new do
        extend LightService::Action

        expects :flag, :default => true
        promises :seen

        executed do |ctx|
          ctx.seen = ctx.flag
        end
      end

      result = flagged_action.execute(:flag => false)

      expect(result.seen).to eq(false)
    end
  end

  context 'when no value is provided' do
    it 'applies the declared default' do
      result = UsesTokenWithDefault.execute

      expect(result[:token]).to eq('fallback-token')
      expect(result.header).to eq('Bearer fallback-token')
    end

    it 'keeps the default after a successful run and records its source' do
      result = UsesTokenWithDefault.execute

      expect(result[:token]).to eq('fallback-token')
      record = result.default_fills.last
      expect(record).not_to be_nil
      expect(record.first).to eq(UsesTokenWithDefault)
      expect(record.last).to eq(:token => 'fallback-token')
    end
  end

  context 'when a previous step produced no result' do
    it 'uses the previous result when the earlier action delivered it' do
      organizer = build_organizer(DeliversToken, UsesTokenWithDefault)

      result = organizer.call

      expect(result[:token]).to eq('from-previous-step')
      expect(result.header).to eq('Bearer from-previous-step')
    end

    it 'falls back to the default when the earlier action delivered nothing' do
      organizer = build_organizer(DeliversNothing, UsesTokenWithDefault)

      result = organizer.call

      expect(result[:token]).to eq('fallback-token')
    end
  end

  context 'when part of the work is cancelled' do
    let(:failing_action) do
      Class.new do
        extend LightService::Action

        expects :name
        expects :retries, :default => 3

        executed do |ctx|
          ctx.fail!('cannot proceed')
        end
      end
    end

    let(:skipping_action) do
      Class.new do
        extend LightService::Action

        expects :name
        expects :retries, :default => 3

        executed do |ctx|
          ctx.skip_remaining!('enough for now')
        end
      end
    end

    let(:later_action) do
      Class.new do
        extend LightService::Action

        expects :attempts, :default => 5
        promises :ran

        executed do |ctx|
          ctx.ran = true
        end
      end
    end

    it 'discards the temporary defaults of the failed run' do
      organizer = build_organizer(failing_action)

      result = organizer.call(:name => 'report')

      expect(result).to be_failure
      expect(result).not_to have_key(:retries)
      expect(result.default_fills).to be_empty
    end

    it 'discards the temporary defaults of a run that skips the rest' do
      organizer = build_organizer(skipping_action)

      result = organizer.call(:name => 'report')

      expect(result).to be_skip_remaining
      expect(result).not_to have_key(:retries)
    end

    it 'does not materialize defaults for actions that never ran' do
      organizer = build_organizer(failing_action, later_action)

      result = organizer.call(:name => 'report')

      expect(result).to be_failure
      expect(result).not_to have_key(:retries)
      expect(result).not_to have_key(:attempts)
      expect(result).not_to have_key(:ran)
    end

    it 'only discards the fills of the cancelled round' do
      first_action = Class.new do
        extend LightService::Action

        expects :greeting, :default => 'hello'
        promises :first_ran

        executed do |ctx|
          ctx.first_ran = true
        end
      end
      organizer = build_organizer(first_action, failing_action)

      result = organizer.call(:name => 'report')

      expect(result).to be_failure
      # The earlier, successfully completed round keeps its values
      expect(result[:greeting]).to eq('hello')
      expect(result[:first_ran]).to eq(true)
      # Only the cancelled round's temporary default is gone
      expect(result).not_to have_key(:retries)
      expect(result.default_fills.map(&:first)).to eq([first_action])
    end

    it 'keeps the value an action wrote over its own default' do
      overwriting_action = Class.new do
        extend LightService::Action

        expects :attempts, :default => 1

        executed do |ctx|
          ctx.attempts = 99
          ctx.fail!('giving up')
        end
      end
      organizer = build_organizer(overwriting_action)

      result = organizer.call

      expect(result).to be_failure
      expect(result[:attempts]).to eq(99)
    end
  end

  context 'with independent consecutive rounds' do
    it 'does not leak temporary defaults into the caller\'s hash' do
      data = {}

      UsesTokenWithDefault.execute(data)

      expect(data).not_to have_key(:token)
    end

    it 'lets a reused input hash drive every round independently' do
      data = {}

      first = UsesTokenWithDefault.execute(data)
      data[:token] = 'explicit-second-round'
      second = UsesTokenWithDefault.execute(data)

      expect(first[:token]).to eq('fallback-token')
      expect(second[:token]).to eq('explicit-second-round')
    end

    it 'recomputes a cancelled round\'s default in the next round' do
      attempts = Class.new do
        extend LightService::Action

        expects :limit
        expects :attempt, :default => 0
        promises :attempt

        executed do |ctx|
          ctx.attempt += 1
          ctx.skip_remaining!('retry') if ctx.attempt < ctx.limit
        end
      end
      organizer = Class.new do
        extend LightService::Organizer

        define_singleton_method(:call) do |data|
          with(data).reduce(
            [reduce_until(->(ctx) { ctx.attempt >= ctx.limit }, attempts)]
          )
        end
      end

      result = organizer.call(:limit => 3)

      expect(result[:attempt]).to eq(3)
    end
  end

  context 'when auditing the source of final data' do
    it 'logs the keys filled by defaults for the action' do
      original_logger = LightService::Configuration.logger
      strio = StringIO.new
      LightService::Configuration.logger = Logger.new(strio)

      begin
        build_organizer(DeliversNothing, UsesTokenWithDefault).call
      ensure
        LightService::Configuration.logger = original_logger
      end

      expect(strio.string).to \
        include('[LightService] -   defaults: :token')
    end
  end

  context 'when reading through Context#fetch' do
    it 'does not overwrite an explicitly false value with a block default' do
      context = LightService::Context.make(:flag => false)

      expect(context.fetch(:flag) { :computed }).to eq(false)
      expect(context[:flag]).to eq(false)
    end

    it 'does not overwrite an explicitly nil value with a block default' do
      context = LightService::Context.make(:flag => nil)

      expect(context.fetch(:flag) { :computed }).to be_nil
      expect(context).to have_key(:flag)
    end

    it 'still computes the block default for a genuinely missing key' do
      context = LightService::Context.make

      expect(context.fetch(:flag) { :computed }).to eq(:computed)
    end
  end

  context 'when an alias target was explicitly written' do
    it 'is not overwritten by re-assigning aliases in the next round' do
      aliased_organizer = Class.new do
        extend LightService::Organizer

        aliases :source => :mirror

        def self.call
          with(:source => 'original').reduce(
            [
              execute(->(ctx) { ctx[:mirror] = 'explicit' }),
              reduce_if(->(_ctx) { true },
                        execute(->(ctx) { ctx[:touched] = true }))
            ]
          )
        end
      end

      result = aliased_organizer.call

      expect(result[:touched]).to eq(true)
      expect(result.each_pair.to_h[:mirror]).to eq('explicit')
    end
  end
end
# rubocop:enable Metrics/BlockLength
