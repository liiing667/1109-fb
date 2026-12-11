# frozen_string_literal: true

require_relative "task"
require_relative "result"
require_relative "task_registry/cancelled_error"
require_relative "task_registry/cancellation"
require_relative "task_registry/slot"

module Dry
  module Monads
    # Keeps track of an interleaved batch of async tasks, such as an
    # outbound check that fans out to several warehouse sites.
    #
    # The registry preserves the order in which tasks were registered,
    # exposes the current status of every site and never re-runs work
    # that has already reached a terminal state. Block-based work is
    # scheduled on an internal pool whose size is bounded by `capacity`,
    # so no matter how many tasks are waiting, at most `capacity` of them
    # run at the same time. A slot released by a finishing task is handed
    # to a single queued task, it is never taken twice.
    #
    # @example registering two same-named results and reading them back
    #   registry = Dry::Monads::TaskRegistry.new(capacity: 2)
    #
    #   registry.register(:site_a) { check_warehouse(:a) }
    #   registry.register(:site_b) { check_warehouse(:b) }
    #
    #   registry.result(:site_a) # => Success("...") or Failure(...)
    #   registry.snapshot        # => { site_a: :success, site_b: :failure }
    #   registry.results         # => { site_a: Success(...), site_b: Failure(...) }
    #
    # @api public
    class TaskRegistry
      # Default upper bound on simultaneously running block-based tasks.
      #
      # @return [Integer]
      def self.default_capacity
        ::Concurrent.processor_count
      end

      # @return [Integer] maximum number of block-based tasks running at once
      attr_reader :capacity

      # @param capacity [Integer] per-request concurrency limit, must be >= 1
      def initialize(capacity: self.class.default_capacity)
        unless capacity.is_a?(::Integer) && capacity >= 1
          raise ::ArgumentError, "capacity must be a positive Integer, #{capacity.inspect} given"
        end

        @capacity = capacity
        @mutex = ::Mutex.new
        @slots = {}
        @running_count = 0
      end

      # Registers a task under `key`.
      #
      # @overload register(key, &block)
      #   Schedules the block on the bounded internal pool. A block taking
      #   an argument receives a {Cancellation} handle it can poll.
      #   @param key [Object] unique site identifier
      #   @return [Object] the key
      #
      # @overload register(key, task:)
      #   Attaches an already-running {Task}. External tasks keep running on
      #   their own executor and do not occupy internal pool slots.
      #   @param key [Object] unique site identifier
      #   @param task [Dry::Monads::Task]
      #   @return [Object] the key
      #
      def register(key, task: Undefined, &block)
        external = !Undefined.equal?(task)

        if external && block
          raise ::ArgumentError, "pass either a task: or a block, not both"
        end

        unless external || block
          raise ::ArgumentError, "register a task: or provide a block"
        end

        if external && !task.is_a?(Task)
          raise ::ArgumentError, "expected a Dry::Monads::Task, #{task.inspect} given"
        end

        @mutex.synchronize do
          if @slots.key?(key)
            raise ::KeyError, "a task is already registered under #{key.inspect}"
          end

          slot =
            if external
              Slot.new(key, external: true)
            else
              Slot.new(key, work: wrap(block))
            end

          @slots[key] = slot

          if external
            attach_external(slot, task)
          else
            dispatch_locked
          end
        end

        key
      end

      alias_method :submit, :register

      # Registers several tasks at once while keeping their given order.
      #
      # @example pairs of key and task
      #   registry.register_many([[:a, task_a], [:b, task_b]])
      #
      # @example hashes with blocks
      #   registry.register_many([
      #     { key: :a, block: -> { do_a } },
      #     { key: :b, task: task_b }
      #   ])
      #
      # @param entries [Array] pairs of `[key, task]` or `{ key:, task:, block: }` hashes
      # @return [Array<Object>] the registered keys, in order
      def register_many(entries = nil, &block)
        entries ||= block&.call

        if entries.nil?
          raise ::ArgumentError, "provide entries or a block returning them"
        end

        entries.map do |entry|
          case entry
          when ::Hash
            key = entry.fetch(:key)
            register(key, task: entry.fetch(:task, Undefined), &entry[:block])
          when ::Array
            key, task = entry
            if task.nil?
              raise ::ArgumentError, "no work given for #{key.inspect}"
            end

            register(key, task: task)
          else
            raise ::ArgumentError, "cannot register #{entry.inspect}"
          end
        end
      end

      # @return [Array<Object>] every key, in registration order
      def keys
        @mutex.synchronize { @slots.keys }
      end

      # @return [Integer] number of registered tasks
      def size
        @mutex.synchronize { @slots.size }
      end

      alias_method :length, :size

      # @param key [Object]
      # @return [Boolean]
      def registered?(key)
        @mutex.synchronize { @slots.key?(key) }
      end

      alias_method :key?, :registered?

      # @param key [Object]
      # @return [Symbol] one of {Slot::STATES}
      def status(key)
        slot!(key).status
      end

      alias_method :state, :status

      # @return [Hash{Object => Symbol}] key/status pairs, in registration order
      def statuses
        @mutex.synchronize { @slots.transform_values(&:status) }
      end

      alias_method :snapshot, :statuses
      alias_method :to_h, :statuses

      # @return [Array<Object>] keys of tasks that have not started yet
      def pending
        select_keys(&:pending?)
      end

      # @return [Array<Object>] keys of tasks currently running
      def running
        select_keys(&:running?)
      end

      # @return [Array<Object>] keys of tasks in a terminal state
      def completed
        select_keys(&:complete?)
      end

      # @return [Boolean] true when every registered task is terminal
      def all_complete?
        @mutex.synchronize { @slots.values.all?(&:complete?) }
      end

      alias_method :all_done?, :all_complete?

      # Iterates over key/slot pairs in registration order.
      #
      # @return [Enumerator]
      def each
        return to_enum(:each) unless block_given?

        @mutex.synchronize { @slots.to_a }.each { |key, slot| yield(key, slot) }
      end

      include ::Enumerable

      # @return [Integer] pool slots currently free for queued block tasks
      def available_slots
        @mutex.synchronize { @capacity - @running_count }
      end

      # Blocks until the task reaches a terminal state or the timeout elapses.
      #
      # @param key [Object]
      # @param timeout [Numeric, nil]
      # @return [Boolean] whether the task is terminal now
      def wait(key, timeout = nil)
        slot!(key).wait(timeout)
      end

      # Blocks until every registered task is terminal.
      #
      # @param timeout [Numeric, nil]
      # @return [Boolean] whether all tasks are terminal now
      def wait_all(timeout = nil)
        slots = @mutex.synchronize { @slots.values }
        deadline = timeout && ::Process.clock_gettime(::Process::CLOCK_MONOTONIC) + timeout

        slots.all? do |slot|
          remaining = deadline && deadline - ::Process.clock_gettime(::Process::CLOCK_MONOTONIC)
          slot.wait(remaining)
        end
      end

      # Returns the business result of a task. Blocks until it is terminal.
      # Repeated reads return the stored {Result}, the underlying work is
      # never run again.
      #
      # @param key [Object]
      # @return [Dry::Monads::Result]
      def result(key)
        slot!(key).result
      end

      alias_method :[], :result
      alias_method :fetch, :result

      # @param key [Object]
      # @return [Object] the unwrapped successful value
      # @raise [Exception] the stored failure reason on failed/cancelled tasks
      def value!(key)
        slot!(key).value!
      end

      # Waits for every task and returns all results in registration order.
      #
      # @return [Hash{Object => Dry::Monads::Result}]
      def results
        wait_all
        @mutex.synchronize { @slots.transform_values(&:result) }
      end

      # @param key [Object]
      # @param timeout [Numeric, nil]
      # @return [Dry::Monads::Result] a Failure(status) on timeout
      def to_result(key, timeout = nil)
        slot!(key).to_result(timeout)
      end

      # Exposes a slot as a plain {Task}.
      #
      # @param key [Object]
      # @return [Dry::Monads::Task]
      def to_task(key)
        slot = slot!(key)
        Task.new { slot.value! }
      end

      # Cancels a round. Pending tasks never start; a running task is asked
      # to stop through its {Cancellation} handle. Results produced before
      # cancellation stay stored and remain readable.
      #
      # @param key [Object]
      # @return [Boolean] whether the slot was cancelled by this call
      def cancel(key)
        slot!(key).cancel!
      end

      # Cancels every non-terminal task and returns the affected keys.
      #
      # @return [Array<Object>]
      def cancel_all
        @mutex.synchronize { @slots.values.select(&:cancel!).map(&:key) }
      end

      alias_method :cancel_round, :cancel_all

      private

      # Adapts zero-arity and one-arity blocks to the slot's calling
      # convention so work can opt into cooperative cancellation.
      def wrap(block)
        case block.arity
        when 0
          ->(_cancellation) { block.call }
        else
          block
        end
      end

      # Starts as many queued tasks as the capacity allows. Must be called
      # while holding @mutex. Every released slot is claimed exactly once
      # because @running_count is bumped before the worker thread starts.
      def dispatch_locked
        while @running_count < @capacity
          slot = @slots.values.find do |candidate|
            candidate.pending? && !candidate.external? && !candidate.cancellation.cancelled?
          end
          break unless slot

          @running_count += 1
          start_worker(slot)
        end
      end

      def start_worker(slot)
        ::Thread.new do
          begin
            slot.run!

            outcome =
              begin
                Result::Success.new(slot.invoke)
              rescue CancelledError => error
                if slot.cancellation.cancelled?
                  nil
                else
                  Result::Failure.new(error)
                end
              rescue ::StandardError => error
                Result::Failure.new(error)
              end

            if outcome
              finish_slot(slot, outcome)
            else
              slot.cancel!
            end
          ensure
            @mutex.synchronize do
              @running_count -= 1
              dispatch_locked
            end
          end
        end
      end

      def finish_slot(slot, outcome)
        @mutex.synchronize do
          slot.finish!(outcome)
        end
      end

      # Observes an externally created task and copies its outcome into the
      # slot once. fmap/or callbacks run at most once and terminal slots
      # reject a second outcome, so reads never re-run the task.
      def attach_external(slot, task)
        task.fmap { |value|
          finish_slot(slot, Result::Success.new(value))
          value
        }.or { |error|
          if error.is_a?(CancelledError) && slot.cancellation.cancelled?
            slot.cancel!
          else
            finish_slot(slot, Result::Failure.new(error))
          end
          Task.pure(error)
        }
      end

      def slot!(key)
        @mutex.synchronize do
          @slots.fetch(key) {
            raise ::KeyError, "no task registered under #{key.inspect}"
          }
        end
      end

      def select_keys
        @mutex.synchronize { @slots.values.select { |slot| yield(slot) }.map(&:key) }
      end
    end

    # Shortcut alias for code that reads better as Task::Registry.
    Task::Registry = TaskRegistry
  end
end
