# frozen_string_literal: true

require 'forwardable'

module Grape
  class Entity
    class Options
      extend Forwardable

      attr_reader :opts_hash

      def_delegators :opts_hash, :dig, :key?, :fetch, :[], :empty?

      def initialize(opts_hash = {})
        @opts_hash = opts_hash
        @has_only = !opts_hash[:only].nil?
        @has_except = !opts_hash[:except].nil?
        @for_nesting_cache = {}
        @should_return_key_cache = {}
      end

      def merge(new_opts)
        return self if new_opts.empty?

        merged = if new_opts.instance_of? Options
                   @opts_hash.merge(new_opts.opts_hash)
                 else
                   @opts_hash.merge(new_opts)
                 end

        Options.new(merged)
      end

      def reverse_merge(new_opts)
        return self if new_opts.empty?

        merged = if new_opts.instance_of? Options
                   new_opts.opts_hash.merge(@opts_hash)
                 else
                   new_opts.merge(@opts_hash)
                 end

        Options.new(merged)
      end

      def ==(other)
        other_hash = other.is_a?(Options) ? other.opts_hash : other
        @opts_hash == other_hash
      end

      def should_return_key?(key)
        return true unless @has_only || @has_except

        only = allowed_key?(only_fields, key)
        except = restricted_key?(except_fields, key)
        only && !except
      end

      def for_nesting(key)
        @for_nesting_cache[key] ||= build_for_nesting(key)
      end

      def only_fields(for_key = nil)
        return nil unless @has_only

        @only_fields ||= @opts_hash[:only].each_with_object({}) do |attribute, allowed_fields|
          build_symbolized_hash(attribute, allowed_fields)
        end

        fields_for_key(@only_fields, for_key)
      end

      def except_fields(for_key = nil)
        return nil unless @has_except

        @except_fields ||= @opts_hash[:except].each_with_object({}) do |attribute, allowed_fields|
          build_symbolized_hash(attribute, allowed_fields)
        end

        fields_for_key(@except_fields, for_key)
      end

      def with_attr_path(part)
        return yield unless part

        stack = opts_hash[:attr_path] ||= []
        stack.push(part)
        begin
          yield
        ensure
          stack.pop
        end
      end

      private

      def build_for_nesting(key)
        Options.new(
          opts_hash.dup.reject { |current_key| current_key == :collection }.merge(
            root: nil,
            only: only_fields(key),
            except: except_fields(key),
            attr_path: opts_hash[:attr_path]
          )
        )
      end

      def build_symbolized_hash(attribute, hash)
        case attribute
        when Hash
          attribute.each do |attr, nested_attrs|
            merge_symbolized_hash!(hash, attr.to_sym, build_symbolized_hash(nested_attrs, {}))
          end
        when Array
          attribute.each { |x| build_symbolized_hash(x, hash) }
        else
          hash[attribute.to_sym] = true
        end

        hash
      end

      # Merge a newly built symbolized specification for the same key into the
      # accumulated one. A plain mention of the key (no nested restriction) is
      # represented by +true+ and must never erase restrictions collected from
      # other entries, e.g. both +:user+ and +{ user: [:name] }+.
      def merge_symbolized_hash!(hash, key, value)
        existing = hash[key]
        hash[key] =
          if existing.is_a?(::Hash) && value.is_a?(::Hash)
            existing.merge(value)
          elsif existing.is_a?(::Hash)
            existing
          elsif value.is_a?(::Hash)
            value
          else
            true
          end
        hash
      end

      # Returns the field specification that applies inside a nesting named
      # +key+. +nil+ means "no restriction at this level", while an empty hash
      # means "the key is selected, but none of its children are".
      def fields_for_key(fields, key)
        return fields if key.nil?
        return nil unless fields.key?(key)

        nested = fields[key]
        nested.is_a?(::Hash) ? nested : nil
      end

      # A key is allowed when there is no restriction at all, the key is
      # selected without a nested restriction (+true+), or it carries nested
      # restrictions (a hash of its children).
      def allowed_key?(fields, key)
        return true if fields.nil?

        fields.key?(key)
      end

      # A key is excluded only when it is explicitly listed on its own.
      # A nested specification (hash) restricts children, not the key itself.
      def restricted_key?(fields, key)
        return false if fields.nil?

        fields[key] == true
      end
    end
  end
end
