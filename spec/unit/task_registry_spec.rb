# frozen_string_literal: true

require "dry/monads/task_registry"

RSpec.describe(Dry::Monads::TaskRegistry) do
  subject(:registry) { described_class.new(capacity: 2) }

  let(:success) { Dry::Monads::Result::Success }
  let(:failure) { Dry::Monads::Result::Failure }

  # A deterministic gate: blocks held inside a work block until #open! is
  # called from the test thread, so completion order can be forced.
  class Gate
    def initialize
      @mutex = Mutex.new
      @condition = ConditionVariable.new
      @open = false
    end

    def hold
      @mutex.synchronize do
        @condition.wait(@mutex) until @open
      end
    end

    def open!
      @mutex.synchronize do
        @open = true
        @condition.broadcast
      end
    end
  end

  describe "#initialize" do
    it "defaults the capacity to the number of processors" do
      expect(described_class.new.capacity).to be(Concurrent.processor_count)
    end

    it "rejects non-positive capacities" do
      expect { described_class.new(capacity: 0) }.to raise_error(ArgumentError, /positive/)
      expect { described_class.new(capacity: 1.5) }.to raise_error(ArgumentError, /positive/)
    end
  end

  describe "#register and ordering" do
    it "keeps keys in application order regardless of completion order" do
      early = Gate.new
      late = Gate.new

      registry.register(:late) { late.hold; :late_value }
      registry.register(:early) { early.hold; :early_value }

      expect(registry.keys).to eql(%i[late early])
      wait_until { registry.statuses == { late: :running, early: :running } }

      early.open!
      expect(registry.wait(:early)).to be(true)
      expect(registry.statuses).to eql(late: :running, early: :success)

      late.open!
      registry.wait_all

      expect(registry.keys).to eql(%i[late early])
      expect(registry.results).to eql(
        late: success[:late_value],
        early: success[:early_value]
      )
    end

    it "stores two same-named results side by side without overwriting" do
      registry.register(:a) { :from_a }
      registry.register(:b) { :from_b }

      expect(registry.result(:a)).to eql(success[:from_a])
      expect(registry.result(:b)).to eql(success[:from_b])
    end

    it "keeps the earlier success readable when a later task fails" do
      gate = Gate.new

      registry.register(:first) { :ok }
      registry.register(:second) { gate.hold; raise "boom" }

      expect(registry.result(:first)).to eql(success[:ok])

      gate.open!
      registry.wait_all

      expect(registry.result(:first)).to eql(success[:ok])
      expect(registry.result(:second)).to be_a_failure
      expect(registry.result(:second).failure.message).to eql("boom")
      expect(registry.snapshot).to eql(first: :success, second: :failure)
    end

    it "rejects duplicate keys so sites cannot shadow each other" do
      registry.register(:a) { 1 }

      expect { registry.register(:a) { 2 } }.to raise_error(KeyError, /already registered/)
    end

    it "requires either a block or a task" do
      expect { registry.register(:x) }.to raise_error(ArgumentError)
      task = Dry::Monads::Task.pure(1)
      expect { registry.register(:x, task: task) { 2 } }.to raise_error(ArgumentError)
      expect { registry.register(:x, task: 1) }.to raise_error(ArgumentError)
    end
  end

  describe "#status" do
    it "reports pending, running and terminal states" do
      gate = Gate.new

      registry = described_class.new(capacity: 1)
      registry.register(:running) { gate.hold; 1 }
      registry.register(:waiting) { 2 }

      wait_until { registry.status(:running) == :running }
      expect(registry.status(:waiting)).to be(:pending)
      expect(registry.status(:running)).to be(:running)
      expect(registry.pending).to eql([:waiting])
      expect(registry.running).to eql([:running])
      expect(registry.completed).to eql([])

      gate.open!
      registry.wait_all

      expect(registry.completed).to eql(%i[running waiting])
      expect(registry.pending).to eql([])
      expect(registry.running).to eql([])
    end

    it "raises a KeyError for unknown sites" do
      expect { registry.status(:nope) }.to raise_error(KeyError, /no task registered/)
      expect { registry.result(:nope) }.to raise_error(KeyError, /no task registered/)
    end

    it "returns false from #wait when the timeout elapses" do
      gate = Gate.new
      registry.register(:slow) { gate.hold; 1 }

      expect(registry.wait(:slow, 0.01)).to be(false)
      gate.open!
      expect(registry.wait(:slow, 1)).to be(true)
    end
  end

  describe "repeated reads" do
    it "does not run a terminal task again" do
      runs = Concurrent::AtomicFixnum.new(0)

      registry.register(:a) { runs.increment; :done }
      registry.wait_all

      3.times do
        expect(registry.result(:a)).to eql(success[:done])
        expect(registry[:a]).to eql(success[:done])
        expect(registry.value!(:a)).to be(:done)
      end

      expect(runs.value).to be(1)
    end

    it "keeps returning the same stored failure" do
      runs = Concurrent::AtomicFixnum.new(0)

      registry.register(:a) do
        runs.increment
        raise "nope"
      end

      2.times do
        expect(registry.result(:a)).to be_a_failure
      end

      expect(runs.value).to be(1)
      expect { registry.value!(:a) }.to raise_error(RuntimeError, "nope")
    end
  end

  describe "#cancel" do
    it "never starts pending work and reports it as cancelled" do
      registry = described_class.new(capacity: 1)
      gate = Gate.new
      started = Queue.new

      registry.register(:busy) { started << true; gate.hold; :ok }
      started.pop
      registry.register(:queued) { flunk("queued work must not run") }

      expect(registry.cancel(:queued)).to be(true)
      expect(registry.status(:queued)).to be(:cancelled)
      expect(registry.result(:queued)).to be_a_failure
      expect(registry.result(:queued).failure).to be_a(described_class::CancelledError)

      gate.open!
      registry.wait_all

      # The running task's business result stays available.
      expect(registry.result(:busy)).to eql(success[:ok])
      expect(registry.snapshot).to eql(busy: :success, queued: :cancelled)
    end

    it "cancels the whole round but keeps results produced before cancellation" do
      gate = Gate.new

      registry.register(:done) { :finished }
      registry.register(:slow) { gate.hold; :never }
      registry.wait(:done)

      cancelled_keys = registry.cancel_all

      expect(cancelled_keys).to eql([:slow])
      expect(registry.result(:done)).to eql(success[:finished])
      expect(registry.status(:slow)).to be(:cancelled)

      gate.open!
      registry.wait_all
      expect(registry.result(:done)).to eql(success[:finished])
    end

    it "supports cooperative cancellation of running work" do
      registry.register(:slow) do |cancellation|
        cancellation.wait(5)
        raise described_class::CancelledError.new(:slow) if cancellation.cancelled?
        :finished
      end

      registry.cancel(:slow)

      expect(registry.wait(:slow, 2)).to be(true)
      expect(registry.status(:slow)).to be(:cancelled)
    end

    it "is a no-op on terminal slots" do
      registry.register(:a) { 1 }
      registry.wait_all

      expect(registry.cancel(:a)).to be(false)
      expect(registry.result(:a)).to eql(success[1])
    end
  end

  describe "capacity and slot release" do
    it "never runs more tasks at once than the capacity" do
      registry = described_class.new(capacity: 3)
      max_seen = Concurrent::AtomicFixnum.new(0)
      in_flight = Concurrent::AtomicFixnum.new(0)
      gates = Array.new(120) { Gate.new }

      120.times do |i|
        gate = gates[i]
        registry.register(i) do
          current = in_flight.increment
          max_seen.update { |old| [old, current].max }
          gate.hold
          in_flight.decrement
          i
        end
      end

      wait_until { registry.running.size == 3 }
      expect(max_seen.value).to be <= 3
      expect(registry.available_slots).to be(0)
      expect(registry.pending.size).to be(117)

      # Release slots one by one: each freed slot must be claimed once.
      gates.each_with_index do |gate, i|
        gate.open!
        wait_until { registry.status(i) == :success }
        expect(max_seen.value).to be <= 3
      end

      registry.wait_all
      expect(in_flight.value).to be(0)
      expect(registry.available_slots).to be(3)
      expect(registry.results.keys).to eql((0...120).to_a)
    end

    it "hands a released slot to exactly one queued task after failures" do
      registry = described_class.new(capacity: 1)
      runs = Concurrent::AtomicFixnum.new(0)

      registry.register(:fail) { runs.increment; raise "boom" }
      registry.register(:next) { runs.increment; :ok }

      registry.wait_all

      expect(runs.value).to be(2)
      expect(registry.result(:next)).to eql(success[:ok])
    end
  end

  describe "external tasks" do
    let(:task) { Dry::Monads::Task }

    it "tracks already-running tasks and stores their results in order" do
      gate = Gate.new
      slow = task.new { gate.hold; :slow }
      fast = task.pure(:fast)

      registry.register(:slow, task: slow)
      registry.register(:fast, task: fast)

      gate.open!
      registry.wait_all

      expect(registry.results).to eql(slow: success[:slow], fast: success[:fast])
    end

    it "captures external failures without touching the other slot" do
      boom = Class.new(StandardError)
      bad = task.failed(boom.new("bad"))
      good = task.pure(:good)

      registry.register(:bad, task: bad)
      registry.register(:good, task: good)

      registry.wait_all

      expect(registry.result(:bad).failure).to be_a(boom)
      expect(registry.result(:good)).to eql(success[:good])
    end

    it "exposes every slot as a task" do
      registry.register(:a) { 41 }

      expect(registry.to_task(:a).value!).to be(41)
    end
  end

  describe "#register_many" do
    it "registers pairs and hashes while preserving order" do
      tasks = [
        [:a, Dry::Monads::Task.pure(1)],
        { key: :b, block: -> { 2 } }
      ]

      expect(registry.register_many(tasks)).to eql(%i[a b])
      registry.wait_all

      expect(registry.results).to eql(a: success[1], b: success[2])
    end
  end

  describe "convenience interface" do
    it "is reachable as Dry::Monads::Task::Registry" do
      expect(Dry::Monads::Task::Registry).to be(described_class)
    end

    it "is enumerable over key/slot pairs in order" do
      registry.register(:a) { 1 }
      registry.register(:b) { 2 }
      registry.wait_all

      expect(registry.map { |key, slot| [key, slot.status] }).to eql(
        [[:a, :success], [:b, :success]]
      )
      expect(registry.all_complete?).to be(true)
    end
  end

  def wait_until(timeout: 2)
    deadline = Time.now + timeout
    sleep(0.005) until yield || Time.now > deadline
    expect(yield).to be(true)
  end
end
