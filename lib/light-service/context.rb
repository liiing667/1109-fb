module LightService
  module Outcomes
    SUCCESS = 0
    FAILURE = 1
  end

  # rubocop:disable Metrics/ClassLength
  class Context < Hash
    attr_accessor :message, :error_code, :current_action, :around_actions,
                  :organized_by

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
      @default_fills = []

      context.to_hash.each { |k, v| self[k] = v }
    end
    # rubocop:enable Metrics/ParameterLists, Lint/MissingSuper

    def self.make(context = {})
      unless context.is_a?(Hash) || context.is_a?(LightService::Context)
        msg = 'Argument must be Hash or LightService::Context'
        raise ArgumentError, msg
      end

      context = new(context) unless context.is_a?(Context)

      context.assign_aliases(context.delete(:_aliases)) if context[:_aliases]
      context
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

    def stop_processing?
      failure? || skip_remaining? || skip_all_remaining?
    end

    # Records which keys were filled in by `expects` defaults, per action
    # run, so the source of every value in the context stays traceable.
    # Each entry is a `[action, { key => filled_value }]` pair.
    def default_fills
      @default_fills ||= []
    end

    # The fills recorded by the latest prepare phase on this context,
    # so a cancelled run can discard exactly the temporary values it
    # introduced - and nothing belonging to other rounds.
    attr_reader :current_default_fill

    def track_default_fill(action, fills)
      @current_default_fill = nil
      return self if fills.nil? || fills.empty?

      @current_default_fill = [action, fills]
      default_fills << @current_default_fill
      self
    end

    # Discards the temporary default values of one recorded run. Values
    # the action replaced with its own writes are left alone, as they
    # are no longer temporary defaults.
    def discard_default_fill(record)
      return self if record.nil?

      default_fills.delete_if { |entry| entry.equal?(record) }
      record.last.each do |key, value|
        delete(key) if key?(key) && self[key] == value
      end
      self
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
      @aliases = aliases

      aliases.each_pair do |key, key_alias|
        # An explicitly set value always wins over the mirrored alias,
        # re-assigning aliases must not overwrite it.
        self[key_alias] = self[key] unless key?(key_alias)
      end
    end

    def aliases
      @aliases ||= {}
    end

    def [](key)
      key = aliases.key(key) || key
      return super(key)
    end

    def fetch(key, default = nil, &blk)
      resolved_key = aliases.key(key) || key
      # An explicitly stored value (even `nil` or `false`) is never
      # mistaken for a missing key nor overwritten by a default.
      return self[key] if key?(resolved_key)

      self[key] = if block_given?
                    super(key, &blk)
                  else
                    super
                  end
    end

    def inspect
      "#{self.class}(#{self}, success: #{success?}, message: #{check_nil(message)}, error_code: " \
        "#{check_nil(error_code)}, skip_remaining: #{@skip_remaining}, " \
        "skip_all_remaining: #{@skip_all_remaining}, aliases: #{@aliases})"
    end

    private

    def check_nil(value)
      return 'nil' unless value

      "'#{value}'"
    end
  end
  # rubocop:enable Metrics/ClassLength
end
