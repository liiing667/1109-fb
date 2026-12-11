# frozen_string_literal: true

require "dry/matcher"
require "dry/transaction/step_failure"

module Dry
  module Transaction
    # @api private
    def self.failure_step_names(failure)
      if failure.is_a?(StepFailure)
        failure.path.map { |step| step.name.to_sym }
      elsif failure.respond_to?(:step)
        [failure.step.name.to_sym]
      else
        []
      end
    end

    # @api private
    def self.failure_step_objects(failure)
      failure.is_a?(StepFailure) ? failure.path : []
    end

    # @api private
    def self.failure_matches_step?(failure, expected)
      names = failure_step_names(failure)
      steps = failure_step_objects(failure)

      case expected
      when Array
        expected_names = expected.map { |step|
          (step.respond_to?(:name) ? step.name : step).to_sym
        }

        return false if expected_names.empty? || expected_names.length > names.length

        names.each_cons(expected_names.length).any? { |slice| slice == expected_names }
      when Regexp
        names.any? { |name| expected.match?(name.to_s) }
      else
        if expected.respond_to?(:name)
          steps.include?(expected) || names.include?(expected.name)
        else
          names.include?(expected.to_sym)
        end
      end
    end

    ResultMatcher = Dry::Matcher.new(
      success: Dry::Matcher::Case.new(
        match: -> result { result.success? },
        resolve: -> result { result.value! }
      ),
      failure: Dry::Matcher::Case.new(
        match: -> result, step_name = nil {
          if !result.failure?
            false
          elsif step_name
            Transaction.failure_matches_step?(result.failure, step_name)
          else
            true
          end
        },
        resolve: -> result {
          failure = result.failure
          failure.is_a?(StepFailure) ? failure.value : failure
        }
      )
    )
  end
end
