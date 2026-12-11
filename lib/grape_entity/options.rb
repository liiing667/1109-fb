# frozen_string_literal: true

require 'forwardable'

module Grape
  class Entity
    class Options
      extend Forwardable

      attr_reader :opts_hash

      def_delegators :opts_hash, :empty?

      def initialize(opts_hash = {}, attr_path: nil, attr_source_path: nil)
        @opts_hash = opts_hash
        @has_only = !opts_hash[:only].nil?
        @has_except = !opts_hash[:except].nil?
        @for_nesting_cache = {}
        @should_return_key_cache = {}
        @attr_path = copy_path(attr_path || opts_hash[:attr_path])
        @attr_source_path = copy_path(attr_source_path || opts_hash[:attr_source_path])
        @track_source_path = !@attr_source_path.nil? ||
                             !opts_hash[:audit_recorder].nil? ||
                             opts_hash[:audit] ||
                             !opts_hash[:attr_source_path].nil?
      end

      def initialize_copy(other)
        super
        @attr_path = copy_path(other.attr_path)
        @attr_source_path = copy_path(other.attr_source_path)
        @for_nesting_cache = {}
        @should_return_key_cache = {}
        @only_fields = nil
        @except_fields = nil
      end

      # Runtime options are intentionally kept separate from the caller's
      # hash.  The attribute path changes while a representation is being
      # built, so mutating the caller's hash would leak the path into any
      # later representation sharing that hash (and into concurrently running
      # representations).
      def [](key)
        case key
        when :attr_path
          @attr_path
        when :attr_source_path, :source_path
          @attr_source_path
        when :attr_source, :source_attribute
          @attr_source_path && @attr_source_path.last
        else
          opts_hash[key]
        end
      end

      def key?(key)
        return !path_value(key).nil? if path_key?(key)

        opts_hash.key?(key)
      end

      def fetch(key, *args, &block)
        if path_key?(key)
          value = path_value(key)
          return value unless value.nil?
        end

        opts_hash.fetch(key, *args, &block)
      end

      def dig(key, *rest)
        return path_value(key) if path_key?(key) && rest.empty?

        if path_key?(key)
          value = path_value(key)
          return nil if value.nil?

          rest.reduce(value) { |memo, part| memo.nil? ? nil : memo.dig(part) }
        else
          opts_hash.dig(key, *rest)
        end
      end

      def attr_path
        @attr_path
      end

      def attr_source_path
        @attr_source_path
      end

      alias source_path attr_source_path

      def attr_source
        @attr_source_path && @attr_source_path.last
      end

      alias source_attribute attr_source

      def attr_path_indices?
        opts_hash.fetch(:attr_path_indices, true)
      end

      # Source paths are only needed for audit reports.  Keeping this check
      # here means ordinary serialization never allocates a second path array.
      def track_source_path?
        @track_source_path
      end

      def merge(new_opts)
        return self if new_opts.empty? &&
                       option_value(new_opts, :attr_path).nil? &&
                       option_value(new_opts, :attr_source_path).nil?

        merged = if new_opts.instance_of? Options
                   @opts_hash.merge(new_opts.opts_hash)
                 else
                   @opts_hash.merge(new_opts)
                 end

        Options.new(
          merged,
          attr_path: option_value(new_opts, :attr_path) || @attr_path,
          attr_source_path: option_value(new_opts, :attr_source_path) || @attr_source_path
        )
      end

      def reverse_merge(new_opts)
        return self if new_opts.empty? &&
                       option_value(new_opts, :attr_path).nil? &&
                       option_value(new_opts, :attr_source_path).nil?

        merged = if new_opts.instance_of? Options
                   new_opts.opts_hash.merge(@opts_hash)
                 else
                   new_opts.merge(@opts_hash)
                 end

        Options.new(
          merged,
          attr_path: @attr_path || option_value(new_opts, :attr_path),
          attr_source_path: @attr_source_path || option_value(new_opts, :attr_source_path)
        )
      end

      def ==(other)
        other_hash = other.is_a?(Options) ? other.opts_hash : other
        @opts_hash == other_hash
      end

      def should_return_key?(key)
        return true unless @has_only || @has_except

        only = only_fields.nil? ||
               only_fields.key?(key)
        except = except_fields&.key?(key) &&
                 except_fields[key] == true
        only && !except
      end

      def for_nesting(key)
        cache_key = [key, copy_path(@attr_path), copy_path(@attr_source_path)]
        @for_nesting_cache[cache_key] ||= build_for_nesting(key)
      end

      def only_fields(for_key = nil)
        return nil unless @has_only

        @only_fields ||= @opts_hash[:only].each_with_object({}) do |attribute, allowed_fields|
          build_symbolized_hash(attribute, allowed_fields)
        end

        only_for_given(for_key, @only_fields)
      end

      def except_fields(for_key = nil)
        return nil unless @has_except

        @except_fields ||= @opts_hash[:except].each_with_object({}) do |attribute, allowed_fields|
          build_symbolized_hash(attribute, allowed_fields)
        end

        only_for_given(for_key, @except_fields)
      end

      def with_attr_path(part)
        return yield unless part

        (@attr_path ||= []).push(part)
        result = yield
        result
      ensure
        @attr_path.pop if part && @attr_path && !@attr_path.empty?
      end

      # Same as #with_attr_path, but also records the source attribute for
      # the current segment.  This makes paths auditable even when several
      # exposures share the same output alias.
      def with_attr_path_segment(part, source)
        return yield unless part

        if track_source_path?
          (@attr_path ||= []).push(part)
          (@attr_source_path ||= []).push(source)
          begin
            yield
          ensure
            @attr_path.pop if @attr_path && !@attr_path.empty?
            @attr_source_path.pop if @attr_source_path && !@attr_source_path.empty?
          end
        else
          (@attr_path ||= []).push(part)
          begin
            yield
          ensure
            @attr_path.pop if @attr_path && !@attr_path.empty?
          end
        end
      end

      # Adds the entry index to the (entry-local) path.  The Options object
      # passed to an array entry is not shared with its siblings, so the
      # index can stay attached when the caller defers serialization.
      def append_array_index(index)
        return self unless attr_path_indices?

        (@attr_path ||= []).push(index)
        (@attr_source_path ||= []).push(index) if track_source_path?
        self
      end

      private

      def path_key?(key)
        key == :attr_path ||
          key == :attr_source_path ||
          key == :source_path ||
          key == :attr_source ||
          key == :source_attribute
      end

      def path_value(key)
        case key
        when :attr_path
          @attr_path
        when :attr_source, :source_attribute
          @attr_source_path && @attr_source_path.last
        else
          @attr_source_path
        end
      end

      def option_value(opts, key)
        opts[key]
      end

      def copy_path(path)
        path.nil? ? nil : path.dup
      end

      def build_for_nesting(key)
        Options.new(
          opts_hash.dup.reject { |current_key| current_key == :collection }.merge(
            root: nil,
            only: only_fields(key),
            except: except_fields(key),
            attr_path: @attr_path&.dup,
            attr_source_path: @attr_source_path&.dup
          ),
          attr_path: @attr_path,
          attr_source_path: @attr_source_path
        )
      end

      def build_symbolized_hash(attribute, hash)
        case attribute
        when Hash
          attribute.each do |attr, nested_attrs|
            hash[attr.to_sym] = build_symbolized_hash(nested_attrs, {})
          end
        when Array
          return attribute.each { |x| build_symbolized_hash(x, {}) }
        else
          hash[attribute.to_sym] = true
        end

        hash
      end

      def only_for_given(key, fields)
        if key && fields[key].is_a?(Array)
          fields[key]
        elsif key.nil?
          fields
        end
      end
    end
  end
end
