# frozen_string_literal: true

module PublicActivity
  # Thread-local, request-scoped storage for the *temporary* per-instance
  # activity options (key, owner, recipient, params and custom fields).
  #
  # Temporary options must never outlive the request that produced them, must
  # never bleed between parallel requests handled by the same model instance
  # and must not cost anything for the common case of plain updates that carry
  # no temporary options at all.
  #
  # The store keeps a stack of active requests. Every request owns an isolated
  # layer mapping a tracked instance ("the original object") to its temporary
  # options, so:
  #
  #   * two parallel requests reusing the very same instance never observe
  #     each other's notes (an empty note stays empty instead of borrowing a
  #     note written by another request), and
  #   * once every request has finished - even when one of them ended with a
  #     failure - every temporary value is discarded instead of leaking into
  #     the next request.
  #
  # A request only ever reads and writes its own, the topmost, layer.
  module RequestStore
    STORE_KEY = :public_activity_request_store
    private_constant :STORE_KEY

    # Number of requests currently active on this thread.
    def self.active_requests
      allocated? ? store[:stack].size : 0
    end

    # Whether temporary, request-scoped options are currently in effect.
    def self.active?
      !current_layer.nil?
    end

    # Whether any per-thread registry has been allocated at all. Plain work
    # outside of a request must never allocate one.
    def self.allocated?
      Thread.current.key?(STORE_KEY) && !Thread.current[STORE_KEY].nil?
    end

    # Runs a block inside a request scope.
    #
    # The first active request lazily creates the per-thread registry and
    # pushes an isolated layer; nested requests push their own layer. When the
    # outermost request leaves the block - for any reason, including a raised
    # exception - the whole registry is removed so no temporary state survives
    # the request.
    def self.with_request
      begin_request
      yield
    ensure
      end_request
    end

    # Opens a request scope without a block. Pair every call with
    # {.end_request}, preferably inside an +ensure+ clause.
    def self.begin_request
      store[:stack] << {}
      nil
    end

    # Closes a request scope previously opened with {.begin_request}. Only the
    # topmost (current) request layer is removed; the outermost request ending
    # drops the whole registry.
    def self.end_request
      return unless Thread.current.key?(STORE_KEY)

      store[:stack].pop
      clear if store[:stack].empty?
      nil
    end

    # Stores a temporary option for +object+ in the current request layer.
    # Returns the stored value.
    def self.put(object, name, value)
      layer = current_layer
      return value unless layer

      layer[object] ||= {}
      layer[object][name.to_sym] = value
      value
    end

    # Reads a temporary option for +object+ from the current request layer.
    # Returns +nil+ when there is no active request, no bucket for the object
    # or no value for +name+.
    def self.get(object, name)
      bucket = current_layer&.[](object)
      bucket ? bucket[name.to_sym] : nil
    end

    # Whether the current request layer holds a bucket (optionally restricted
    # to +name+) for +object+. Never initializes the registry.
    def self.key?(object, name = nil)
      layer = current_layer
      return false unless layer&.key?(object)

      name.nil? ? true : layer[object].key?(name.to_sym)
    end

    # Removes every temporary option stored for +object+ in the current request
    # layer. Used once an activity has been successfully created from them.
    def self.delete(object)
      current_layer&.delete(object)
    end

    # Drops the whole per-thread registry.
    def self.clear
      Thread.current[STORE_KEY] = nil
    end

    # The current request's isolated layer, or +nil+ outside of a request so
    # callers fall back to plain instance variables without paying for (or
    # populating) request state.
    def self.current_layer
      return nil unless Thread.current.key?(STORE_KEY)

      store[:stack].last
    end

    def self.store
      Thread.current[STORE_KEY] ||= { stack: [] }
    end
    private_class_method :store
  end
end
