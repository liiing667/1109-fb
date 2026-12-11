# frozen_string_literal: true

require 'active_support'
require 'active_support/core_ext'
require 'grape_entity/audit'

module Grape
  class Entity
    module Exposure
      class Base
        attr_reader :attribute, :is_safe, :documentation, :override, :conditions, :for_merge

        def self.new(attribute, options, conditions, ...)
          super(attribute, options, conditions).tap { |e| e.setup(...) }
        end

        def initialize(attribute, options, conditions)
          @attribute = attribute.try(:to_sym)
          @options = options
          key = options[:as] || attribute
          @key = key.respond_to?(:to_sym) ? key.to_sym : key
          @is_safe = options[:safe]
          @default_value = options[:default]
          @for_merge = options[:merge]
          @attr_path_proc = options[:attr_path]
          @documentation = options[:documentation]
          @override = options[:override]
          @conditions = conditions
          @has_fallback = options.key?(:fallback)
          @fallback = options[:fallback]
          @source = options[:source]
          @freshness = options[:freshness]
        end

        def dup(&block)
          self.class.new(*dup_args, &block)
        end

        def dup_args
          [@attribute, @options, @conditions.map(&:dup)]
        end

        def ==(other)
          self.class == other.class &&
            @attribute == other.attribute &&
            @options == other.options &&
            @conditions == other.conditions
        end

        def setup; end

        def nesting?
          false
        end

        # if we have any nesting exposures with the same name.
        def deep_complex_nesting?(entity) # rubocop:disable Lint/UnusedMethodArgument
          false
        end

        def valid?(entity)
          is_delegatable = entity.delegator.delegatable?(@attribute) || entity.respond_to?(@attribute, true)
          if @is_safe
            is_delegatable
          else
            is_delegatable || raise(
              NoMethodError,
              "#{entity.class.name} missing attribute `#{@attribute}' on #{entity.object}"
            )
          end
        end

        def value(_entity, _options)
          raise NotImplementedError
        end

        def serializable_value(entity, options)
          if audit_enabled?(options) || @has_fallback
            serializable_value_with_diagnostics(entity, options)
          else
            serialize_value(valid_value(entity, options))
          end
        end

        def valid_value(entity, options)
          return unless valid?(entity)

          output = value(entity, options)
          output.blank? && !@default_value.nil? ? @default_value : output
        end

        def should_return_key?(options)
          options.should_return_key?(@key)
        end

        def conditional?
          !@conditions.empty?
        end

        def conditions_met?(entity, options)
          @conditions.all? { |condition| condition.met? entity, options }
        end

        def should_expose?(entity, options)
          should_return_key?(options) && conditions_met?(entity, options)
        end

        def attr_path(entity, options)
          if @attr_path_proc
            entity.exec_with_object(options, &@attr_path_proc)
          else
            key(entity)
          end
        end

        def key(entity = nil)
          @key.respond_to?(:call) ? entity.exec_with_object(@options, &@key) : @key
        end

        def dynamic_key?
          @key.respond_to?(:call)
        end

        def with_attr_path(entity, options, &block)
          path_part = attr_path(entity, options)
          options.with_attr_path_segment(path_part, @attribute, &block)
        end

        def override?
          @override
        end

        # Whether a successful value should be retained in a full audit.  A
        # container exposure delegates to its children, so retaining the
        # container as well would duplicate the same evidence.
        def audit_leaf?
          true
        end

        protected

        attr_reader :options

        private

        def serialize_value(partial_output)
          if partial_output.respond_to?(:serializable_hash)
            partial_output.serializable_hash
          elsif partial_output.is_a?(Array) && partial_output.all? { |o| o.respond_to?(:serializable_hash) }
            partial_output.map(&:serializable_hash)
          elsif partial_output.is_a?(Hash)
            partial_output.each do |key, value|
              partial_output[key] = value.serializable_hash if value.respond_to?(:serializable_hash)
            end
          else
            partial_output
          end
        end

        def serializable_value_with_diagnostics(entity, options)
          begin
            partial_output = valid_value(entity, options)
          rescue StandardError => e
            if @has_fallback
              partial_output = evaluate_fallback(entity, options, e)
              record_diagnostic(entity, options, partial_output, e, true)
              return serialize_value(unwrap_cached_value(partial_output))
            end

            if audit_enabled?(options)
              record_diagnostic(entity, options, Grape::Entity::Audit::OMITTED, e, false)
              return Grape::Entity::Audit::OMITTED
            end

            raise
          end

          if audit_retain_all?(options) && audit_leaf?
            record_diagnostic(entity, options, partial_output, nil, false)
          end
          serialize_value(partial_output)
        end

        def audit_enabled?(options)
          !options[:audit_recorder].nil?
        end

        def audit_retain_all?(options)
          recorder = options[:audit_recorder]
          recorder ? recorder.retain_all? : false
        end

        def evaluate_fallback(entity, options, error)
          evaluate_option(@fallback, entity, options, error: error)
        end

        def evaluate_source(entity, options)
          value = evaluate_option(@source, entity, options)
          value.nil? ? @attribute : value
        rescue StandardError
          @attribute
        end

        def evaluate_freshness(entity, options)
          freshness = evaluate_option(@freshness, entity, options)
          if freshness.is_a?(Hash)
            {
              source: freshness[:source] || freshness['source'],
              updated_at: freshness[:updated_at] || freshness['updated_at']
            }
          else
            { source: nil, updated_at: freshness }
          end
        rescue StandardError
          {}
        end

        def evaluate_option(value, entity, options, error: nil)
          return value unless value.respond_to?(:call)

          first_argument = error || entity.object
          case value.arity
          when 0
            entity.instance_exec(&value)
          when 1
            entity.instance_exec(first_argument, &value)
          when 2
            entity.instance_exec(first_argument, options, &value)
          else
            entity.instance_exec(error, entity.object, options, &value)
          end
        end

        def unwrap_cached_value(value)
          value.is_a?(Grape::Entity::Audit::Cached) ? value.value : value
        end

        def record_diagnostic(entity, options, raw_value, error, fallback)
          recorder = options[:audit_recorder]
          return unless recorder

          cached = raw_value.is_a?(Grape::Entity::Audit::Cached) ? raw_value : nil
          freshness = evaluate_freshness(entity, options)
          recorder.record(
            path: (options[:attr_path] || []).dup,
            source_path: (options[:attr_source_path] || []).dup,
            attribute: @attribute,
            key: safe_key(entity),
            source: cached&.source || freshness[:source] || evaluate_source(entity, options),
            updated_at: cached&.updated_at || freshness[:updated_at],
            fallback: fallback,
            error: error
          )
        end

        def safe_key(entity)
          key(entity)
        rescue StandardError
          @attribute
        end
      end
    end
  end
end
