# frozen_string_literal: true

module Grape
  class Entity
    # Audit support for representations whose fields are fetched from
    # independent local sources.
    #
    # Normal representations never allocate an audit recorder.  When auditing
    # is requested, diagnostics are scoped to the current representation and
    # are recorded per field path, so a failure in one array entry (or in one
    # request) cannot mark a sibling entry or a later request as stale.
    module Audit
      def self.represent(entity_class, objects, options = {})
        entity_class.represent_with_audit(objects, options)
      end

      # A value that came from a cache.  The date and source are carried along
      # so the audit report can explain how old the value is.
      class Cached
        attr_reader :value, :source, :updated_at

        def initialize(value, source: nil, updated_at: nil, date: nil)
          @value = value
          @source = source
          @updated_at = updated_at || date
        end
      end

      # Marker returned when an audited field raised and no fallback was
      # declared.  The output builder skips it while keeping the error in the
      # diagnostic report.
      class Omitted
        def inspect
          '#<Grape::Entity::Audit::Omitted>'
        end
      end

      OMITTED = Omitted.new.freeze

      # One auditable field result.  Successful fields are only retained when
      # the caller explicitly asks for a full audit (see Recorder#retain_all?).
      class Diagnostic
        attr_reader :path, :source_path, :attribute, :key, :source,
                    :updated_at, :fallback, :error

        def initialize(path:, source_path:, attribute:, key:, source:,
                       updated_at:, fallback:, error:)
          @path = Array(path).dup
          @source_path = Array(source_path).dup
          @attribute = attribute
          @key = key
          @source = source
          @updated_at = updated_at
          @fallback = fallback
          @error = serialize_error(error)
        end

        def fallback?
          @fallback
        end
        alias stale? fallback?

        def success?
          !@fallback && @error.nil?
        end

        def error_class
          @error && @error[:class]
        end

        def error_message
          @error && @error[:message]
        end

        def to_h
          {
            path: Array(@path).dup,
            source_path: Array(@source_path).dup,
            attribute: @attribute,
            key: @key,
            source: @source,
            updated_at: @updated_at,
            fallback: @fallback,
            error: @error
          }
        end

        private

        def serialize_error(error)
          return nil unless error
          return error if error.is_a?(Hash)

          {
            class: error.class.name,
            message: error.message
          }
        end
      end

      # Per-representation diagnostic store.  The lock only protects the
      # recorder object itself; the path and failure state live in each
      # entity's own Options instance.
      class Recorder
        def initialize(retain_all: false)
          @retain_all = retain_all
          @diagnostics = []
          @mutex = Mutex.new
        end

        def retain_all?
          @retain_all
        end

        def record(path:, source_path:, attribute:, key:, source:,
                   updated_at:, fallback:, error:)
          return unless @retain_all || fallback || error

          diagnostic = Diagnostic.new(
            path: path,
            source_path: source_path,
            attribute: attribute,
            key: key,
            source: source,
            updated_at: updated_at,
            fallback: fallback,
            error: error
          )
          @mutex.synchronize { @diagnostics << diagnostic }
          diagnostic
        end

        def diagnostics
          @mutex.synchronize { @diagnostics.dup }
        end

        def count
          @mutex.synchronize { @diagnostics.size }
        end

        def clear
          @mutex.synchronize { @diagnostics.clear }
        end

        def empty?
          @mutex.synchronize { @diagnostics.empty? }
        end
      end

      # Result returned by Entity.represent_with_audit.
      class Response
        attr_reader :data, :diagnostics

        def initialize(data:, diagnostics:)
          @data = data
          @diagnostics = diagnostics
        end

        def fields
          diagnostics
        end

        def [](key)
          @data[key]
        end

        def fallbacks
          diagnostics.select(&:fallback?)
        end
        alias stale fallbacks

        def errors
          diagnostics.select { |diagnostic| diagnostic.error && !diagnostic.fallback? }
        end

        def all_errors
          diagnostics.select { |diagnostic| diagnostic.error }
        end

        def success?
          fallbacks.empty? && errors.empty?
        end

        def to_h
          {
            data: @data,
            diagnostics: @diagnostics.map(&:to_h)
          }
        end

        def as_json(_options = nil)
          to_h
        end

        def to_json(*args)
          to_h.to_json(*args)
        end
      end

      # Descriptive aliases for callers that prefer field/report terminology.
      Field = Diagnostic
      Report = Response
      Value = Cached
    end
  end
end
