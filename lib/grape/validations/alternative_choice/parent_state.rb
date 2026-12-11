# frozen_string_literal: true

module Grape
  module Validations
    module AlternativeChoice
      # Resolves the optional selection shared by the elements of an Array
      # scope for one request. A parent selection either names one of the
      # alternative fields directly or names it through a selector key. Lazy
      # providers are memoized only for the selected field.
      class ParentState
        SELECTOR_KEYS = %i[selected choice kind mechanism].freeze
        private_constant :SELECTOR_KEYS

        def initialize(root, parent_key, fields, providers)
          @parent = parent_key ? read_key(root, parent_key) : nil
          @fields = fields
          @providers = (providers || {}).transform_keys(&:to_sym)
          @provider_values = {}
        end

        def selected_field
          return nil unless @parent.is_a?(Hash)

          direct_choices = @fields.select { |field| effective?(read_key(@parent, field)) }
          return direct_choices.first if direct_choices.one?

          selector = SELECTOR_KEYS.map { |key| read_key(@parent, key) }.find { |value| !value.nil? }
          field = normalize_selector(selector)
          field if @fields.include?(field)
        end

        def value_for(field)
          direct = read_key(@parent, field) if @parent.is_a?(Hash)
          return direct if effective?(direct)

          provider = @providers[field]
          return nil unless provider.respond_to?(:call)

          @provider_values.fetch(field) do
            @provider_values[field] = provider.call
          end
        end

        def effective?(value)
          !Grape::Util::Scrub.blank?(value)
        end

        private

        def normalize_selector(value)
          return value.to_sym if value.is_a?(String) || value.is_a?(Symbol)

          value
        end

        def read_key(hash, key)
          return hash[key] if hash.key?(key)

          string_key = key.to_s
          hash[string_key] if hash.key?(string_key)
        end
      end
    end
  end
end
