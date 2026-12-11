# frozen_string_literal: true

module Grape
  module Validations
    module Validators
      # Enforces the one-of contract for coordinated alternative fields in
      # repeated Array elements. Explicit blanks do not count as choices and
      # never inherit another element's value; a parent selection can provide
      # the default for an element that omitted its selected field.
      class AlternativeChoiceValidator < MultipleParamsBase
        def validate!(params)
          parent = AlternativeChoice::ParentState.new(
            params,
            options[:parent],
            group,
            options[:providers]
          )
          errors = []

          @iterator.each(params) do |element, _sent|
            next unless hash_like?(element)

            errors.concat(element_errors(element, parent))
          end

          raise Grape::Exceptions::ValidationArrayErrors.new(errors) if errors.any?
        end

        private

        def element_errors(element, parent)
          choices = group.map do |field|
            [field, read_key(element, field), explicit_key?(element, field)]
          end
          effective = choices.select { |field, value, explicit| explicit && parent.effective?(value) }

          return [conflict_error(effective.map(&:first))] if effective.length > 1
          return [] if effective.one?

          return [] if inherit_parent_default!(element, parent)

          [missing_error]
        end

        def inherit_parent_default!(element, parent)
          field = parent.selected_field
          return false unless field
          return false if explicit_key?(element, field)

          value = parent.value_for(field)
          return false unless parent.effective?(value)

          write_key(element, field, value)
          true
        end

        def conflict_error(fields)
          Grape::Exceptions::Validation.new(
            params: full_names(fields),
            message: options[:conflict_message] || options[:message] || :alternative_choice_conflict
          )
        end

        def missing_error
          Grape::Exceptions::Validation.new(
            params: all_keys,
            message: options[:message] || :alternative_choice_missing
          )
        end

        def explicit_key?(hash, key)
          hash.key?(key) || hash.key?(key.to_s)
        end

        def read_key(hash, key)
          return hash[key] if hash.key?(key)

          string_key = key.to_s
          hash[string_key] if hash.key?(string_key)
        end

        def write_key(hash, key, value)
          actual_key =
            if hash.key?(key)
              key
            elsif hash.key?(key.to_s)
              key.to_s
            else
              key
            end
          hash[actual_key] = value
        end
      end
    end
  end
end
