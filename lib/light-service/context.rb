module LightService
  module Outcomes
    SUCCESS = 0
    FAILURE = 1
  end

  # rubocop:disable Metrics/ClassLength
  class Context < Hash
    INTERNAL_SCOPE_KEYS = %i[_aliases _before_actions _after_actions].freeze

    attr_accessor :message, :error_code, :current_action, :around_actions,
                  :organized_by
    attr_reader :parent_context

    # rubocop:disable Metrics/ParameterLists, Lint/MissingSuper
    def initialize(context = {},
                   outcome = Outcomes::SUCCESS,
                   message = '',
                   error_code = nil)
      @outcome = outcome
      @message = message
      @error_code = error_code
      @skip_remaining = false
      @skip_all_remaining = false
      @parent_context = nil
      @aliases = {}

      context.to_hash.each { |k, v| self[k] = v }
    end
    # rubocop:enable Metrics/ParameterLists, Lint/MissingSuper

    def self.make(context = {})
      unless context.is_a?(Hash) || context.is_a?(LightService::Context)
        msg = 'Argument must be Hash or LightService::Context'
        raise ArgumentError, msg
      end

      if context.is_a?(Context)
        context
      else
        context = new(context)
      end

      if context.own_key?(:_aliases)
        context.assign_aliases(context.delete(:_aliases))
      end
      context
    end

    # Builds an isolated child scope that can read every value visible to its
    # parent without copying it. Writes stay local to the child until the scope
    # is merged back into the parent through {#merge_scope!}.
    def self.make_scope(parent)
      raise ArgumentError, 'Parent must be a LightService::Context' \
        unless parent.is_a?(Context)

      child = new
      child.instance_variable_set(:@parent_context, parent)
      child.around_actions = parent.around_actions
      child.organized_by = parent.organized_by
      child
    end

    def add_to_context(values)
      merge! values
    end

    def success?
      @outcome == Outcomes::SUCCESS
    end

    def failure?
      success? == false
    end

    def root?
      parent_context.nil?
    end

    def stop_processing?
      failure? || skip_remaining? || skip_all_remaining?
    end

    def skip_remaining?
      @skip_remaining
    end

    def skip_all_remaining?
      @skip_all_remaining
    end

    def reset_skip_remaining!
      @message = nil
      @skip_remaining = false
    end

    def outcome
      warning_msg = '`Context#outcome` attribute reader is ' \
                    'DEPRECATED and will be removed'
      LightService::Deprecation.warn(warning_msg)
      @outcome
    end

    def succeed!(message = nil, options = {})
      @message = Configuration.localization_adapter.success(message,
                                                            current_action,
                                                            options)
      @outcome = Outcomes::SUCCESS
    end

    def fail!(message = nil, options_or_error_code = {})
      options_or_error_code ||= {}

      if options_or_error_code.is_a?(Hash)
        error_code = options_or_error_code.delete(:error_code)
        options = options_or_error_code
      else
        error_code = options_or_error_code
        options = {}
      end

      @message = Configuration.localization_adapter.failure(message,
                                                            current_action,
                                                            options)
      @error_code = error_code
      @outcome = Outcomes::FAILURE
    end

    def fail_and_return!(*args)
      fail!(*args)
      throw(:jump_when_failed)
    end

    def fail_with_rollback!(message = nil, error_code = nil)
      fail!(message, error_code)
      raise FailWithRollbackError
    end

    def skip_all!(message = nil)
      warning_msg = "Using skip_all! has been deprecated, " \
                    "please use `skip_remaining!` instead."
      LightService::Deprecation.warn(warning_msg)

      skip_remaining!(message)
    end

    def skip_remaining!(message = nil)
      @message = message
      @skip_remaining = true
    end

    def skip_all_remaining!(message = nil)
      @message = message
      @skip_all_remaining = true
    end

    def define_accessor_methods_for_keys(keys)
      return if keys.empty?

      Array(keys).each do |key|
        next if respond_to?(key.to_sym)

        define_singleton_method(key.to_s) { fetch(key) }
        define_singleton_method("#{key}=") { |value| self[key] = value }
      end
    end

    def assign_aliases(aliases)
      @aliases = aliases.to_h

      aliases.each_pair do |key, key_alias|
        self[key_alias] = self[key]
      end
    end

    def aliases
      @aliases ||= {}
    end

    def [](key)
      resolved = aliases.key(key) || key
      return super(resolved) if own_key?(resolved)
      return parent_context[key] unless root?

      super(resolved)
    end

    # Presence has to follow the whole scope chain, otherwise verifiers could
    # not see values the action inherited from an enclosing organizer.
    def key?(key)
      resolved = aliases.key(key) || key
      own_key?(resolved) || (!root? && parent_context.key?(key))
    end
    alias has_key? key?

    # Checks only the current scope, never its parents.
    def own_key?(key)
      super(key)
    end

    def keys
      root? ? super : super | parent_context.keys
    end

    def each_pair(&block)
      return super(&block) if root?

      keys.each { |key| yield(key, self[key]) }
      self
    end
    alias each each_pair

    # The keys only this scope owns, excluding everything inherited from its
    # parent. These are the legitimate results handed back when the scope ends.
    def keys_without_parent
      Hash.instance_method(:keys).bind(self).call
    end

    def fetch(key, *args, &blk)
      return self[key] if key?(key)

      value = block_given? ? super(key, &blk) : super(key, *args)
      self[key] = value
    end

    # Reads a value the scope owns directly, without walking up to its parent.
    def own_fetch(key)
      Hash.instance_method(:fetch).bind(self).call(key)
    end

    def inspect
      "#{self.class}(#{own_hash}, success: #{success?}, message: #{check_nil(message)}, error_code: " \
        "#{check_nil(error_code)}, skip_remaining: #{@skip_remaining}, " \
        "skip_all_remaining: #{@skip_all_remaining}, aliases: #{@aliases})"
    end

    def to_hash
      own_hash
    end

    def own_hash
      Hash[keys_without_parent.map { |key| [key, own_fetch(key)] }]
    end

    # Hands the sub-process results back to its enclosing scope. The outcome
    # and short-circuit flags are always propagated, while data writes are
    # only merged when the sub-process did not fail. This keeps the parent's
    # already accumulated results intact when the sub-process fails.
    def merge_scope!(child)
      propagate_state(child)
      return self if child.failure?

      private_keys = INTERNAL_SCOPE_KEYS | child.aliases.values
      child.keys_without_parent.each do |key|
        next if private_keys.include?(key)

        self[key] = child.own_fetch(key)
      end
      self
    end

    private

    # Copies the execution state directly. Going through fail!/succeed! would
    # re-translate an already localized message against the wrong action.
    def propagate_state(child)
      @outcome = child.instance_variable_get(:@outcome)
      @message = child.message
      @error_code = child.error_code
      @current_action = child.current_action
      @skip_all_remaining = true if child.skip_all_remaining?
    end

    def check_nil(value)
      return 'nil' unless value

      "'#{value}'"
    end
  end
  # rubocop:enable Metrics/ClassLength
end
