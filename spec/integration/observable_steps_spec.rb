# frozen_string_literal: true

RSpec.describe "observable required and optional steps" do
  include Dry::Monads[:result]

  def build_transaction(&block)
    Class.new do
      include Dry::Transaction

      class_eval(&block)
    end.new
  end

  describe "required steps" do
    it "turns a required tee failure into the transaction failure" do
      transaction = build_transaction do
        step :prepare
        tee :record, required: true
        step :publish

        def prepare(input)
          Success(input)
        end

        def record(_input)
          Failure("receipt rejected")
        end

        def publish(input)
          Success(input)
        end
      end

      result, report = transaction.call_with_report("id" => 1)

      expect(result).to eq(Failure("receipt rejected"))
      expect(report.receipt(:record).required?).to be(true)
      expect(report.receipt(:record).failed?).to be(true)
      expect(report.receipt(:publish)).to be_nil
      expect(report.actionable?).to be(true)
    end

    it "stops a required step that exceeds its timeout" do
      transaction = build_transaction do
        tee :record, required: true, timeout: 0.02
        step :publish

        def record(_input)
          sleep 1
          true
        end

        def publish(input)
          Success(input)
        end
      end

      started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      result, report = transaction.call_with_report("id" => 1)
      elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started

      expect(elapsed).to be < 0.5
      expect(result).to be_failure
      expect(result.failure).to be_a(Dry::Transaction::StepTimeoutError)
      expect(report.receipt(:record).timed_out?).to be(true)
      expect(report.receipt(:record).terminal_state).to eq(:timed_out)
      expect(report.receipt(:publish)).to be_nil
      expect(report.confirmed?).to be(false)
    end
  end

  describe "optional tee steps" do
    it "continues the main result when an optional tee times out" do
      transaction = build_transaction do
        step :prepare
        tee :metrics, timeout: 0.02
        step :publish

        def prepare(input)
          Success(input)
        end

        def metrics(_input)
          sleep 1
          true
        end

        def publish(input)
          Success(input.merge(published: true))
        end
      end

      started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      result, report = transaction.call_with_report("id" => 1)
      elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started

      expect(elapsed).to be < 0.5
      expect(result).to eq(Success("id" => 1, published: true))
      expect(report.succeeded?).to be(true)
      expect(report.confirmed?).to be(true)
      expect(report.actionable?).to be(true)
      expect(report.receipt(:metrics).timed_out?).to be(true)
      expect(report.receipt(:metrics).terminal_state).to eq(:ignored_timeout)
      expect(report.receipt(:publish).succeeded?).to be(true)
    end

    it "records the configured conventions separately from actual invocations" do
      transaction = build_transaction do
        tee :metrics, timeout: 0.1
        step :publish

        def metrics(_input)
          true
        end

        def publish(input)
          Success(input)
        end
      end

      _result, report = transaction.call_with_report("id" => 1)

      expect(report.conventions).to eq(
        [
          {name: :metrics, policy: :optional, timeout: 0.1},
          {name: :publish, policy: :required, timeout: nil}
        ]
      )
      expect(report.invocations.map(&:step_name)).to eq([:metrics, :publish])
      expect(report.to_h.keys).to include(:conventions, :invocations, :status, :confirmed)
    end
  end

  describe "isolated concurrent runs" do
    it "keeps each run's input and receipts on that run" do
      transaction = build_transaction do
        map :prepare
        tee :record

        def prepare(input)
          sleep(input[:delay])
          input
        end

        def record(_input)
          true
        end
      end

      runs = [
        {"id" => "first", "delay" => 0.05},
        {"id" => "second", "delay" => 0.01}
      ].map { |input|
        Thread.new do
          transaction.run(input)
        end
      }.map(&:value)

      expect(runs.map { |run| run.report.input[:id] }).to contain_exactly("first", "second")
      expect(runs.map { |run| run.report.receipt(:record).input[:id] }).to contain_exactly("first", "second")
      expect(transaction.last_run).to be_nil
    end

    it "does not let mutable input from one run leak into another run's events" do
      transaction = build_transaction do
        map :prepare

        def prepare(input)
          input[:prepared] = true
          input
        end
      end

      subscriber = Class.new do
        attr_reader :inputs

        def initialize
          @inputs = []
          @mutex = Mutex.new
        end

        def on_step(event)
          @mutex.synchronize { @inputs << event[:args].first }
        end
      end.new
      transaction.subscribe(subscriber)

      [
        {"id" => "first"},
        {"id" => "second"}
      ].map { |input|
        Thread.new { transaction.call(input) }
      }.each(&:join)

      expect(subscriber.inputs.map { |input| input[:id] }).to contain_exactly("first", "second")
      expect(subscriber.inputs).to all(satisfy { |input| !input.key?(:prepared) })
    end
  end

  describe "confirmed observations" do
    it "does not invoke a memoized tee again for the same confirmed input" do
      calls = 0
      calls_mutex = Mutex.new

      transaction = build_transaction do
        tee :observe, memoize: true

        define_method(:observe) do |_input|
          calls_mutex.synchronize { calls += 1 }
          sleep 0.02
          true
        end
      end

      first = transaction.run("id" => 1)
      second = transaction.run("id" => 1)
      third = transaction.run("id" => 2)

      expect(calls).to eq(2)
      expect(first.report.receipt(:observe).invoked?).to be(true)
      expect(second.report.receipt(:observe).reused?).to be(true)
      expect(third.report.receipt(:observe).invoked?).to be(true)
    end

    it "keeps the observation cache bounded" do
      calls = 0
      transaction = Class.new do
        include Dry::Transaction(max_cache_entries: 2)

        tee :observe, cache: true

        define_method(:observe) do |_input|
          calls += 1
          true
        end
      end.new

      transaction.run("id" => 1)
      transaction.run("id" => 2)
      transaction.run("id" => 3)
      transaction.run("id" => 1)

      expect(calls).to eq(4)
      expect(transaction.observation_memoizer.size).to eq(2)
    end
  end
end
