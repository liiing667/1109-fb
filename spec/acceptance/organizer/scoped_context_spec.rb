require 'spec_helper'

RSpec.describe 'Scoped organizer contexts' do
  # Two sub-processes each produce their own `result`. The parent explicitly
  # decided `result` is `false`, which must not be mistaken for a missing key.
  class FalseResultOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        execute(->(ctx) { ctx[:result] = false }),
        execute(->(ctx) { ctx[:result] = ctx.fetch(:result, :default) })
      ]
    end
  end

  it 'keeps an explicitly false result instead of substituting the default' do
    result = FalseResultOrganizer.call(LightService::Context.make)

    expect(result[:result]).to eq(false)
  end

  it 'only fills in the default when the key is genuinely missing' do
    action = Class.new do
      extend LightService::Action
      executed { |ctx| ctx[:number] = ctx.fetch(:number, 0) + 1 }
    end

    result = action.execute(LightService::Context.make)
    expect(result[:number]).to eq(1)
  end

  # A sub-process declares its own alias. A sibling sub-process running in the
  # same round must never resolve its queries through that alias.
  class AliasedSubOrganizer
    extend LightService::Organizer

    aliases :source => :destination

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [execute(->(ctx) { ctx[:source] = 'from-sub-process' })]
    end
  end

  class SiblingQueryOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [execute(->(ctx) { ctx[:sibling_lookup] = ctx[:destination] })]
    end
  end

  class IsolatedAliasesOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [AliasedSubOrganizer, SiblingQueryOrganizer]
    end
  end

  it 'does not leak sub-process aliases into a sibling branch' do
    result = IsolatedAliasesOrganizer.call(LightService::Context.make)

    expect(result[:source]).to eq('from-sub-process')
    expect(result[:sibling_lookup]).to be_nil
    expect(result).not_to include(:destination)
  end

  # The parent accumulated results before entering the sub-process. When the
  # sub-process fails, those parent results have to survive the merge.
  class FailingSubOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        execute(->(ctx) { ctx[:sub_only] = 'sub value' }),
        execute(&:fail!)
      ]
    end
  end

  class FailingMergeOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        execute(->(ctx) { ctx[:parent_result] = 'parent value' }),
        FailingSubOrganizer
      ]
    end
  end

  it 'preserves the parent results when a sub-process merge fails' do
    result = FailingMergeOrganizer.call(LightService::Context.make)

    expect(result).to be_failure
    expect(result[:parent_result]).to eq('parent value')
    expect(result[:sub_only]).to be_nil
  end

  # Empty, false, independently aliased and short-circuiting flows all run
  # interleaved within the same process. Each read/write must hit its own
  # scope while still seeing what the enclosing scope provides.
  class IndependentAliasOrganizer
    extend LightService::Organizer

    aliases :shared => :local_view

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [execute(->(ctx) { ctx[:observed] = ctx[:local_view] })]
    end
  end

  class MultiLevelShortCircuitOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        execute(->(ctx) { ctx[:before] = true }),
        reduce_if(
          ->(ctx) { ctx[:shared] },
          [
            execute(->(ctx) { ctx[:inside] = true }),
            execute(&:skip_all_remaining!),
            execute(->(ctx) { ctx[:never] = true })
          ]
        ),
        execute(->(ctx) { ctx[:after] = true })
      ]
    end
  end

  class InterleavedFlowsOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        IndependentAliasOrganizer,
        MultiLevelShortCircuitOrganizer,
        execute(->(ctx) { ctx[:empty_view] = ctx.fetch(:missing, nil) })
      ]
    end
  end

  it 'keeps interleaved scopes independent while sharing parent data' do
    ctx = LightService::Context.make(:shared => 'shared value')
    result = InterleavedFlowsOrganizer.call(ctx)

    expect(result[:observed]).to eq('shared value')
    expect(result[:before]).to eq(true)
    expect(result[:inside]).to eq(true)
    expect(result[:never]).to be_nil
    expect(result[:after]).to be_nil
    expect(result[:empty_view]).to be_nil
    expect(result).not_to include(:local_view)
  end

  # Large shared fields must be readable from a sub-process without being
  # duplicated into every nested scope.
  class ReadingSubOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [execute(->(ctx) { ctx[:seen_size] = ctx[:large_payload].size })]
    end
  end

  class NoFullCopyOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [ReadingSubOrganizer]
    end
  end

  it 'enters and exits a sub-process without copying the shared payload' do
    large_payload = Array.new(10_000) { |i| i }
    ctx = LightService::Context.make(:large_payload => large_payload)

    result = NoFullCopyOrganizer.call(ctx)

    expect(result[:seen_size]).to eq(10_000)
    expect(result[:large_payload]).to equal(large_payload)
  end

  # A sub-process hands its results back to the parent while the parent's own
  # context object remains the one returned to callers.
  class DeclaredResultOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        execute(->(ctx) { ctx[:declared] = 'handed back' }),
        execute(->(ctx) { ctx[:internal_scratch] = 'stays local' })
      ]
    end
  end

  class ParentOfDeclaredResultOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [DeclaredResultOrganizer]
    end
  end

  it 'returns the sub-process context with its declared results' do
    sub_result = DeclaredResultOrganizer.call(LightService::Context.make)
    expect(sub_result[:declared]).to eq('handed back')
    expect(sub_result[:internal_scratch]).to eq('stays local')

    root = LightService::Context.make
    parent_result =
      ParentOfDeclaredResultOrganizer.call(root)
    expect(parent_result[:declared]).to eq('handed back')
    expect(parent_result).to equal(root)
  end
end
