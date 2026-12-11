# frozen_string_literal: true

module Enumerize
  class Attribute
    attr_reader :klass, :name, :values, :default_value, :i18n_scope, :skip_validations_value, :arguments

    def initialize(klass, name, options={})
      raise ArgumentError, ':in option is required' unless options[:in]
      raise ArgumentError, ':scope option does not work with option :multiple' if options[:multiple] && options[:scope]

      extend Multiple if options[:multiple]

      @klass  = klass
      @name   = name.to_sym
      @i18n_scope = options[:i18n_scope]
      @arguments = options

      value_class = options.fetch(:value_class, Value)
      @values = Array(options[:in]).map { |v| value_class.new(self, *v).freeze }

      # Public names and persisted physical values live in two distinct
      # namespaces. Keeping them in a single hash made a public name that
      # happens to look like another value's physical representation (e.g. a
      # numeric string name next to integer-backed legacy rows) silently
      # shadow the physical value. Rows written with the old integer and rows
      # written through the new name then resolved to different states even
      # though they shared the same column.
      @value_hash = Hash[@values.map { |v| [v.to_s, v] }]
      @physical_value_hash = Hash[@values.map { |v| [v.value.to_s, v] }]

      if options[:default]
        @default_value = find_default_value(options[:default])
        raise ArgumentError, 'invalid default value' unless @default_value
      end

      @skip_validations_value = options.fetch(:skip_validations, false)
    end

    def find_default_value(value)
      if value.respond_to?(:call)
        value
      else
        find_value_for_assignment(value)
      end
    end

    def find_value(value)
      return nil if value.nil?

      # Physical values are the authoritative representation persisted in the
      # database. Resolve them first so legacy integer rows keep mapping to the
      # same enumerized value regardless of which (possibly numeric-looking)
      # public names are declared in the compatibility release.
      physical = @physical_value_hash[value.to_s]
      physical || @value_hash[value.to_s]
    end

    # Lookup restricted to the public name namespace. This is the lookup used
    # when coercing user/form input, where an ambiguous token must not be
    # reinterpreted as a legacy physical value.
    def find_value_by_name(value)
      @value_hash[value.to_s] unless value.nil?
    end

    # Lookup restricted to the persisted physical value namespace. Reading
    # columns back from the database always goes through this path so numeric
    # public names can never hijack legacy integer data.
    def find_value_by_physical_value(value)
      @physical_value_hash[value.to_s] unless value.nil?
    end

    # Resolution for assignments and form/query params: the public name
    # namespace is authoritative for string/symbol input (form params, JSON,
    # the new public API), while a real Integer token is treated strictly as a
    # legacy physical code. This is what keeps a numeric-looking public name
    # ("2") from hijacking an old integer write (2) when the column is an
    # integer column.
    def find_value_for_assignment(value)
      return nil if value.nil?

      if value.is_a?(Integer)
        @physical_value_hash[value.to_s]
      else
        @value_hash[value.to_s] || @physical_value_hash[value.to_s]
      end
    end

    def find_values(*values)
      values.map { |value| find_value(value) }.compact
    end

    def find_values_for_assignment(*values)
      values.map { |value| find_value_for_assignment(value) }.compact
    end

    def each_value
      values.each { |value| yield value }
    end

    def value?(value)
      values.include?(value)
    end

    def i18n_scopes
      @i18n_scopes ||= if i18n_scope
        Array(i18n_scope)
      elsif @klass.respond_to?(:model_name)
        ["enumerize.#{@klass.model_name.i18n_key}.#{name}"]
      else
        []
      end
    end

    def options(options = {})
      values = if options.empty?
        @values
      else
        raise ArgumentError, 'Options cannot have both :only and :except' if options[:only] && options[:except]

        only = Array(options[:only]).map(&:to_s)
        except = Array(options[:except]).map(&:to_s)

        @values.reject do |value|
          if options[:only]
            !only.include?(value)
          elsif options[:except]
            except.include?(value)
          end
        end
      end

      values.map { |v| [v.text, v.to_s] }
    end

    def respond_to_missing?(method, include_private=false)
      @value_hash.include?(method.to_s) || super
    end

    def define_methods!(mod)
      mod.module_eval <<-RUBY, __FILE__, __LINE__ + 1
        def #{name}
          if defined?(super)
            self.class.enumerized_attributes[:#{name}].find_value_by_physical_value(super)
          elsif respond_to?(:read_attribute)
            self.class.enumerized_attributes[:#{name}].find_value_by_physical_value(read_attribute(:#{name}))
          else
            if defined?(@#{name})
              self.class.enumerized_attributes[:#{name}].find_value_by_physical_value(@#{name})
            else
              @#{name} = nil
            end
          end
        end

        def #{name}=(new_value)
          allowed_value_or_nil = self.class.enumerized_attributes[:#{name}].find_value_for_assignment(new_value)
          allowed_value_or_nil = allowed_value_or_nil.value unless allowed_value_or_nil.nil?

          if defined?(super)
            super allowed_value_or_nil
          elsif respond_to?(:write_attribute, true)
            write_attribute '#{name}', allowed_value_or_nil
          else
            @#{name} = allowed_value_or_nil
          end

          _enumerized_values_for_validation['#{name}'] = new_value.nil? ? nil : new_value.to_s

          allowed_value_or_nil
        end

        def #{name}_text
          self.#{name} && self.#{name}.text
        end

        def #{name}_value
          self.#{name} && self.#{name}.value
        end
      RUBY
    end

    private

    def method_missing(method)
      if @value_hash.include?(method.to_s)
        find_value(method)
      else
        super
      end
    end
  end

  module Multiple
    def find_default_value(value)
      if value.respond_to?(:call)
        value
      else
        find_values(*value)
      end
    end

    def define_methods!(mod)
      mod.module_eval <<-RUBY, __FILE__, __LINE__ + 1
        def #{name}
          unless defined?(@_#{name}_enumerized_set)
            if defined?(super)
              @_#{name}_enumerized_set = Enumerize::Set.from_persisted(self, self.class.enumerized_attributes[:#{name}], super)
            elsif respond_to?(:read_attribute)
              @_#{name}_enumerized_set = Enumerize::Set.from_persisted(self, self.class.enumerized_attributes[:#{name}], read_attribute(:#{name}))
            else
              if defined?(@#{name})
                @_#{name}_enumerized_set = Enumerize::Set.from_persisted(self, self.class.enumerized_attributes[:#{name}], @#{name})
              else
                self.#{name} = []
              end
            end
          end

          @_#{name}_enumerized_set
        end

        def #{name}=(values)
          @_#{name}_enumerized_set = Enumerize::Set.new(self, self.class.enumerized_attributes[:#{name}], values)
          raw_values = self.#{name}.values.map(&:value)

          if defined?(super)
            super raw_values
          elsif respond_to?(:write_attribute, true)
            write_attribute '#{name}', raw_values
          else
            @#{name} = raw_values
          end

          _enumerized_values_for_validation['#{name}'] = values.respond_to?(:map) ? values.reject(&:blank?).map(&:to_s) : values

          self.#{name}
        end
      RUBY
    end
  end
end
