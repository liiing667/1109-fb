# frozen_string_literal: true

module Alba
  # Keeps track of objects that are currently being serialized and objects that
  # have already been serialized in the current serialization run.
  #
  # A context is intentionally scoped to one top-level serialization call. It is
  # passed down to nested resources so that a shared object is expanded once and
  # cycles can be detected without relying on object equality.
  #
  # @api private
  class SerializationContext
    Entry = Struct.new(:state, :value)
    private_constant :Entry

    def initialize
      @entries = {}
    end

    # @return [Entry, nil]
    def [](key)
      @entries[key]
    end

    def start(key)
      @entries[key] = Entry.new(:in_progress, nil)
    end

    def finish(key, value)
      @entries[key] = Entry.new(:done, value)
    end

    def abort(key)
      @entries.delete(key)
    end
  end
end
