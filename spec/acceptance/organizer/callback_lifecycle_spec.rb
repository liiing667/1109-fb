require 'spec_helper'

RSpec.describe LightService::Organizer do
  class CallbackLifecycleError < StandardError; end

  class CallbackLifecycleStore
    def initialize
      @mutex = Mutex.new
      @receipts = []
    end

    def record_receipt(receipt)
      @mutex.synchronize { @receipts << receipt }
    end

    def receipts
      @mutex.synchronize { @receipts.dup }
    end
  end

  class CallbackLifecycleIterateAction
    extend LightService::Action

    expects :callback,
            :callback_lifecycle_items,
            :callback_lifecycle_log

    executed do |ctx|
      items = ctx[:callback_lifecycle_items]
      stage = ctx[:callback_lifecycle_stage]

      items.each do |item|
        ctx[:callback_lifecycle_item] = item
        ctx[:callback_lifecycle_log] << {
          :type => :iteration,
          :stage => stage,
          :item => item,
          :context_id => ctx.object_id,
          :callback => ctx[:callback],
          :callback_id => ctx[:callback].object_id
        }

        callback_result = ctx.callback.call(ctx)

        ctx[:callback_lifecycle_log] << {
          :type => :callback_return,
          :stage => stage,
          :item => item,
          :same_context => callback_result.equal?(ctx),
          :callback_id => ctx[:callback].object_id
        }
      end
    end
  end

  class CallbackLifecycleOrganizer
    extend LightService::Organizer

    def self.call(ctx)
      with(ctx).reduce(actions)
    end

    def self.actions
      [
        with_callback(CallbackLifecycleIterateAction, [
          ->(ctx) do
            ctx[:callback_lifecycle_log] << {
              :type => :stage_enter,
              :stage => :outer_callback,
              :item => ctx[:callback_lifecycle_item],
              :callback_id => ctx[:callback].object_id
            }
            ctx[:callback_lifecycle_stage] = :inner
            ctx[:callback_lifecycle_items] = %w[inner-1 inner-2]
          end,
          with_callback(CallbackLifecycleIterateAction, [
            ->(ctx) do
              ctx[:callback_lifecycle_log] << {
                :type => :stage_enter,
                :stage => :inner_callback,
                :item => ctx[:callback_lifecycle_item],
                :callback_id => ctx[:callback].object_id
              }
            end,
            ->(ctx) do
              store = ctx[:callback_lifecycle_store]
              return unless store

              store.record_receipt(
                :task_id => ctx[:callback_lifecycle_task_id],
                :item => ctx[:callback_lifecycle_item],
                :context_id => ctx.object_id,
                :callback => ctx[:callback],
                :callback_id => ctx[:callback].object_id,
                :thread_id => Thread.current.object_id
              )
            end,
            ->(ctx) do
              ctx[:callback_lifecycle_log] << {
                :type => :contact,
                :stage => :inner,
                :item => ctx[:callback_lifecycle_item]
              }

              should_fail =
                ctx[:callback_lifecycle_fail_when] &&
                ctx[:callback_lifecycle_fail_item] == ctx[:callback_lifecycle_item]

              if should_fail
                raise CallbackLifecycleError,
                      "failed at #{ctx[:callback_lifecycle_item]}"
              end
            end
          ])
        ])
      ]
    end
  end

  def lifecycle_context(overrides = {})
    LightService::Context.make({
      :callback_lifecycle_items => ['outer-1'],
      :callback_lifecycle_stage => :outer,
      :callback_lifecycle_log => [],
      :callback_lifecycle_store => nil
    }.merge(overrides))
  end

  def event_sequence(log)
    log.map { |event| [event[:type], event[:stage], event[:item]] }
  end

  expected_sequence = [
    [:iteration, :outer, 'outer-1'],
    [:stage_enter, :outer_callback, 'outer-1'],
    [:iteration, :inner, 'inner-1'],
    [:stage_enter, :inner_callback, 'inner-1'],
    [:contact, :inner, 'inner-1'],
    [:callback_return, :inner, 'inner-1'],
    [:iteration, :inner, 'inner-2'],
    [:stage_enter, :inner_callback, 'inner-2'],
    [:contact, :inner, 'inner-2'],
    [:callback_return, :inner, 'inner-2'],
    [:callback_return, :outer, 'outer-1']
  ]

  it 'keeps callback order, inputs and completion identity while restoring the prior callable' do
    original_calls = []
    original_callback = lambda do |context|
      original_calls << context.object_id
      context
    end
    ctx = lifecycle_context(:callback => original_callback)

    result = CallbackLifecycleOrganizer.call(ctx)

    expect(result).to equal(ctx)
    expect(event_sequence(ctx[:callback_lifecycle_log])).to eq(expected_sequence)
    expect(ctx[:callback_lifecycle_log].all? do |event|
      event[:context_id].nil? || event[:context_id] == ctx.object_id
    end).to be(true)
    returns = ctx[:callback_lifecycle_log].select do |event|
      event[:type] == :callback_return
    end
    expect(returns.all? { |event| event[:same_context] }).to be(true)
    expect(ctx[:callback]).to equal(original_callback)

    expect(ctx.callback.call(ctx)).to equal(ctx)
    expect(original_calls).to eq([ctx.object_id])
  end

  it 'restores the callback after failure and does not retain stale context across repeats' do
    ctx = lifecycle_context

    3.times do
      ctx[:callback_lifecycle_log] = []
      ctx[:callback_lifecycle_items] = ['outer-1']
      ctx[:callback_lifecycle_stage] = :outer
      ctx[:callback_lifecycle_fail_when] = true
      ctx[:callback_lifecycle_fail_item] = 'inner-1'

      expect do
        CallbackLifecycleOrganizer.call(ctx)
      end.to raise_error(CallbackLifecycleError, /inner-1/)
      expect(ctx[:callback]).to be_nil

      failed_sequence = event_sequence(ctx[:callback_lifecycle_log])
      expect(failed_sequence).to include([:contact, :inner, 'inner-1'])
      expect(failed_sequence).not_to include([:contact, :inner, 'inner-2'])

      ctx[:callback_lifecycle_log] = []
      ctx[:callback_lifecycle_items] = ['outer-1']
      ctx[:callback_lifecycle_stage] = :outer
      ctx[:callback_lifecycle_fail_when] = false

      result = CallbackLifecycleOrganizer.call(ctx)

      expect(result).to equal(ctx)
      expect(ctx[:callback]).to be_nil
      expect(event_sequence(ctx[:callback_lifecycle_log])).to eq(expected_sequence)
    end
  end

  it 'does not install or notify through a callback after skip or failure' do
    skipped_ctx = lifecycle_context
    skipped_ctx.skip_remaining!

    skipped_result = CallbackLifecycleOrganizer.call(skipped_ctx)

    expect(skipped_result).to be_success
    expect(skipped_ctx[:callback]).to be_nil
    expect(skipped_ctx[:callback_lifecycle_log]).to eq([])

    failed_ctx = lifecycle_context
    failed_ctx.fail!('stopped before the callback stage')

    failed_result = CallbackLifecycleOrganizer.call(failed_ctx)

    expect(failed_result).to be_failure
    expect(failed_ctx[:callback]).to be_nil
    expect(failed_ctx[:callback_lifecycle_log]).to eq([])
  end

  it 'keeps parallel task callback receipts tied to their own context and worker reuse' do
    store = CallbackLifecycleStore.new
    contexts = 3.times.map do |task_id|
      lifecycle_context(
        :callback_lifecycle_store => store,
        :callback_lifecycle_task_id => task_id,
        :callback_lifecycle_fail_when => task_id == 1,
        :callback_lifecycle_fail_item => 'inner-1'
      )
    end

    work = Queue.new
    contexts.each { |ctx| work << ctx }
    errors = Queue.new
    workers = 2.times.map do
      Thread.new do
        loop do
          ctx = work.pop
          break if ctx.nil?

          begin
            CallbackLifecycleOrganizer.call(ctx)
          rescue StandardError => error
            errors << [ctx[:callback_lifecycle_task_id], error]
          end
        end
      end
    end
    2.times { work << nil }
    workers.each(&:join)

    expect(errors.size).to eq(1)
    failed_task_id, failure = errors.pop
    expect(failed_task_id).to eq(1)
    expect(failure.message).to include('inner-1')
    contexts.each { |ctx| expect(ctx[:callback]).to be_nil }

    receipts = store.receipts
    receipts_by_task = receipts.group_by { |receipt| receipt[:task_id] }

    expect(receipts.size).to eq(5)
    expect(receipts_by_task.keys.sort).to eq([0, 1, 2])
    expect(receipts_by_task[0].size).to eq(2)
    expect(receipts_by_task[1].size).to eq(1)
    expect(receipts_by_task[2].size).to eq(2)

    contexts.each do |ctx|
      task_id = ctx[:callback_lifecycle_task_id]
      inner_events = ctx[:callback_lifecycle_log].select do |event|
        event[:type] == :iteration && event[:stage] == :inner
      end

      inner_events.each do |event|
        receipt = receipts_by_task[task_id].find do |candidate|
          candidate[:item] == event[:item]
        end

        expect(receipt).not_to be_nil
        expect(receipt[:context_id]).to eq(ctx.object_id)
        expect(receipt[:callback_id]).to eq(event[:callback].object_id)
        expect(receipt[:callback]).to equal(event[:callback])
      end
    end

    receipts.group_by { |receipt| receipt[:callback_id] }.each_value do |group|
      expect(group.map { |receipt| receipt[:task_id] }.uniq).to eq([group.first[:task_id]])
    end

    receipts_by_thread = receipts.group_by { |receipt| receipt[:thread_id] }
    expect(receipts_by_thread.size).to be <= 2
    expect(receipts_by_thread.values.any? do |group|
      group.map { |receipt| receipt[:task_id] }.uniq.size > 1
    end).to be(true)
  end
end

RSpec.describe LightService::Orchestrator do
  include_context 'expect orchestrator warning'

  class CallbackLifecycleDeprecatedOrganizer
    extend LightService::Orchestrator

    def self.call(ctx)
      with(ctx).reduce(steps)
    end

    def self.steps
      [
        with_callback(CallbackLifecycleIterateAction, [
          ->(ctx) { ctx[:callback_lifecycle_deprecated_ran] = true },
          ->(ctx) do
            if ctx[:callback_lifecycle_fail_deprecated]
              raise CallbackLifecycleError, 'deprecated callback failure'
            end
          end
        ])
      ]
    end
  end

  it 'restores the deprecated callback after an exception' do
    ctx = LightService::Context.make(
      :callback_lifecycle_items => ['one'],
      :callback_lifecycle_log => [],
      :callback_lifecycle_stage => :outer,
      :callback_lifecycle_fail_deprecated => true
    )

    expect do
      CallbackLifecycleDeprecatedOrganizer.call(ctx)
    end.to raise_error(CallbackLifecycleError, /deprecated callback failure/)

    expect(ctx[:callback]).to be_nil
    expect(ctx[:callback_lifecycle_deprecated_ran]).to eq(true)
  end

  it 'restores the previous deprecated callback after success' do
    previous_callback = ->(_ctx) { :previous }
    ctx = LightService::Context.make(
      :callback => previous_callback,
      :callback_lifecycle_items => %w[one two],
      :callback_lifecycle_log => [],
      :callback_lifecycle_stage => :outer
    )

    result = CallbackLifecycleDeprecatedOrganizer.call(ctx)

    expect(result).to equal(ctx)
    expect(ctx[:callback]).to equal(previous_callback)
    expect(ctx[:callback_lifecycle_deprecated_ran]).to eq(true)
  end
end
