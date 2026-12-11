# frozen_string_literal: true

module Dry
  module Transaction
    # A wrapper for storing together the step that failed
    # and value describing the failure.
    class StepFailure
      # An ordered list of steps in an active failure path.
      #
      # The entries are Step objects, but comparing with step names is
      # convenient when building diagnostics:
      #
      #   failure.path == [:intake, :verify]
      #
      class Path < Array
        def ==(other)
          return super unless other.is_a?(Array)
          return super if other.all? { |entry| entry.respond_to?(:name) }

          map { |entry|
            entry.respond_to?(:name) ? entry.name : entry
          } == other.map { |entry|
            entry.respond_to?(:name) ? entry.name : entry
          }
        end
        alias_method :eql?, :==
      end

      attr_reader :step
      attr_reader :value

      # @api private
      attr_reader :path_parent
      alias_method :parent, :path_parent
      # @api private
      attr_reader :wrapper_step
      alias_method :attributed_step, :wrapper_step
      alias_method :current_step, :wrapper_step

      # @api private
      def self.call(step, value)
        # rubocop:disable Style/CaseEquality
        if self === value
          value.with_step(step)
        else
          failure = new(step, value)
          yield if block_given?
          failure
        end
        # rubocop:enable Style/CaseEquality
      end

      def initialize(step, value, path_parent: nil, wrapper_step: nil, cause: nil)
        @step = step
        @value = value.is_a?(StepFailure) ? value.value : value
        @path_parent = path_parent
        @wrapper_step = wrapper_step || step
        @cause = cause
      end

      # Wrap an existing failure with the step currently propagating it.
      # The leaf step (and therefore `#step`) stays the actual step that
      # produced the failure, while `#path` describes the active branch.
      #
      # @api private
      def with_step(step)
        self.class.new(
          self.step,
          value,
          path_parent: self,
          wrapper_step: step,
          cause: self
        )
      end

      # Steps from the outermost active branch to the step that actually
      # failed.
      def path
        steps = []
        node = self

        while node
          steps << node.wrapper_step
          node = node.path_parent
        end

        Path.new(steps.reverse)
      end
      alias_method :steps, :path
      alias_method :failure_path, :path

      # The names of the active branch steps, in the same order as `#path`.
      def step_names
        path.map(&:name)
      end
      alias_method :names, :step_names
      alias_method :path_names, :step_names

      # The actual failures along the active branch. This is intentionally
      # built lazily: successful transactions never allocate this data.
      def failures
        path.map { |path_step| self.class.new(path_step, value) }
      end

      # Failure wrapper nodes from the outermost branch to the leaf.
      # Unlike `#failures`, these are the wrappers themselves, so each node
      # can retain its own cause chain.
      def failure_chain
        chain = []
        node = self

        while node
          chain << node
          node = node.path_parent
        end

        chain.reverse
      end

      def outer_step
        path.first
      end
      alias_method :root_step, :outer_step
      alias_method :branch, :outer_step
      alias_method :first_step, :outer_step

      def failed_step
        step
      end
      alias_method :leaf_step, :failed_step
      alias_method :last_step, :failed_step

      def values
        path.map { value }
      end
      alias_method :failure_values, :values

      def original_value
        value
      end
      alias_method :root_cause, :original_value
      alias_method :error, :original_value

      # The immediate cause of this failure: the wrapped failure for an outer
      # branch step, or the original failure value for the leaf step.
      def cause
        @cause || value
      end
      alias_method :failure, :cause

      def ==(other)
        if other.is_a?(Symbol) || other.is_a?(String)
          step == other
        elsif other.is_a?(self.class)
          other.step == step &&
            other.value == value &&
            other.path == path
        else
          value == other
        end
      end

      def inspect
        "#<#{self.class.name} step=#{step.name.inspect} path=#{step_names.inspect} value=#{value.inspect}>"
      end

      def method_missing(name, *args, &block)
        if value.respond_to?(name)
          value.public_send(name, *args, &block)
        else
          super
        end
      end

      def respond_to_missing?(name, include_private = false)
        value.respond_to?(name, include_private) || super
      end
    end
  end
end
