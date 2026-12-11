# frozen_string_literal: true

require "dry/core"
require "dry/events"
require "dry/monads"
require "dry/matcher"
require "dry/transaction/version"
require "dry/transaction/step_adapters"
require "dry/transaction/builder"
require "dry/transaction/errors"

module Dry
  # Business transaction DSL
  module Transaction
    def self.included(klass)
      klass.include(Dry::Transaction())
    end
  end

  # Build a module to make your class a business transaction.
  #
  # A business transaction is a series of callable operation objects that
  # receive input and produce an output.
  #
  # The operations can be instance methods, or objects addressable via `#[]` in
  # a container object that you pass when mixing in this module. The operations
  # must respond to `#call(input, *args)`.
  #
  # Each operation will be called in the order it was specified in your
  # transaction, with its output passed as the input to the next operation.
  # Operations will only be called if the previous step was a success.
  #
  # A step is successful when it returns a [dry-monads](dry-monads) `Success`
  # object wrapping its output value. A step is a failure when it returns a
  # `Failure` object.  If your operations already return a `Success` or `Failure`, they
  # can be added to your operation as plain `step` steps.
  #
  # Add operation to your transaction with the `step` method.
  #
  # If your operations don't already return `Success` or `Failure`, then they can be
  # added to the transaction with the following steps:
  #
  # * `check` --- wrap original input in `Success` or `Failure` according to operation
  #   return value, and pass it as output.
  # * `map`   --- wrap the output of the operation in a `Success`
  # * `try`   --- wrap the output of the operation in a `Success`, unless a certain
  #   exception is raised, which will be caught and returned as a `Failure`.
  # * `tee`   --- ignore the output of the operation and pass through its original
  #   input as a `Success`
  #
  # Steps also accept execution policy options:
  #
  # * `required:` --- whether a failed or timed-out step aborts the transaction.
  #   `check` defaults to required, while `tee` defaults to optional.
  # * `timeout:` --- an execution budget in seconds. Optional steps record a
  #   timeout and continue; required steps fail the transaction.
  # * `memoize:` --- for `tee`, reuse a confirmed observation for the same input.
  #
  # Transaction-level defaults can be supplied to `Dry::Transaction` itself,
  # for example `Dry::Transaction(step_timeout: 0.5, max_cache_entries: 256)`.
  #
  # Every call produces a per-run report. Use `#call_with_report` or inspect
  # `#last_report` to reconcile declared policies, actual invocations, timeouts,
  # and receipt states.
  #
  # [dry-monads]: https://rubygems.org/gems/dry-monads
  #
  # @example
  #   class MyTransaction
  #     include Dry::Transaction(container: MyContainer)
  #
  #     step :first_step, with: "my_container.operations.first"
  #     step :second_step
  #
  #     def second_step(input)
  #       result = do_something_with(input)
  #       Success(result)
  #     end
  #   end
  #
  #   my_transaction = MyTransaction.new
  #   my_transaction.call(some_input)
  #
  # @param container [#[]] the operations container
  # @param step_adapters [#[]] (Dry::Transaction::StepAdapters) a
  # custom container of step adapters
  #
  # @return [Module] the transaction module
  #
  # @api public
  def self.Transaction(container: nil, step_adapters: Transaction::StepAdapters, **options)
    Transaction::Builder.new(container: container, step_adapters: step_adapters, **options)
  end
end
