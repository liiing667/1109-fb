# frozen_string_literal: true

require 'dentaku/trace/event'

module Dentaku
  # A Trace records the evidence of one real evaluation: which identifiers were
  # actually read (and the value each read resolved to, including values hidden
  # by an inner binding of the same name), which branch of every IF / CASE was
  # taken, and which short-circuited operands -- and whole branches -- were
  # never evaluated.
  #
  # The trace is carried through the evaluation inside the context hash under
  # the reserved key {CONTEXT_KEY}. It therefore travels with the evaluation
  # itself: inner bindings built with `context.merge(...)` (CASE, the enum
  # functions, nested expressions) keep the same trace, while the AST nodes
  # stay untouched and remain safe to cache and reuse across evaluations.
  #
  # Recording never drives evaluation. Nodes only call into the trace while
  # they are already computing their own value, so an unexecuted branch can
  # never be evaluated just to explain it.
  class Trace
    # reserved context key, in the same double-underscore namespace as
    # __evaluation_mode and __static_dependencies
    CONTEXT_KEY = :__trace

    attr_reader :expression, :events

    def initialize(expression = nil)
      @expression = expression
      @events = []
      @sequence = 0
      @scope_level = 0
      @mutex = Mutex.new
    end

    # Fetch the trace attached to a context, or nil when this evaluation is
    # not being traced.
    def self.from(context)
      context[CONTEXT_KEY]
    end

    # Attach this trace to a context hash without mutating the caller's hash.
    def bind(context)
      context.merge(CONTEXT_KEY => self)
    end

    # Open an inner binding for the duration of the block (the enum functions
    # and other constructs that resolve an identifier against a
    # `context.merge`). Reads recorded at a positive level are reported as
    # :binding, so the same name read outside and inside an inner scope stays
    # distinguishable. The level is always restored, even if the block raises.
    def with_scope
      @mutex.synchronize { @scope_level += 1 }
      begin
        yield
      ensure
        @mutex.synchronize { @scope_level -= 1 if @scope_level.positive? }
      end
    end

    def scope_level
      @mutex.synchronize { @scope_level }
    end

    def record(type, **details)
      @mutex.synchronize do
        event_details = details.merge(scope: @scope_level)
        @events << Event.new(@sequence, type, event_details)
        @sequence += 1
      end
      self
    end

    # every identifier read, in evaluation order, including repeated reads and
    # reads shadowed by an inner binding
    def identifier_reads
      @events.select { |event| event.type == :identifier }
    end

    # the branch decisions made by IF and CASE while evaluating
    def branches
      @events.select { |event| event.type == :branch }
    end

    # operands and branches that real evaluation skipped because of
    # short-circuiting; these are reported explicitly so they are never
    # mistaken for evidence of a payment or a matched tier
    def skipped
      @events.select { |event| event.type == :skipped }
    end

    # the decision actually made by each IF / CASE, in evaluation order. Each
    # entry names the construct, the choice that was taken (:then/:else for IF;
    # :then/:else for a matched CASE tier) and the switch/predicate value that
    # drove it -- the "business tier" the calculation really passed through.
    def decisions
      branches.each_with_object([]) do |event, out|
        details = event.details
        next if details[:construct] == :case && details[:choice] == :when
        next if details[:construct] == :case && details[:choice] == :switch

        out << details
      end
    end

    # identifier reads that actually fed the result, as name/value pairs,
    # de-duplicated per read (repeated reads stay repeated). Unexecuted
    # branches never contribute here because their identifiers were never read.
    def data_used
      identifier_reads.map { |event| [event.details[:name], event.details[:value]] }
    end

    # ordered values observed for one identifier name; a name bound both
    # externally and inside an inner scope appears once per actual read
    def reads_for(name)
      key = name.to_s
      identifier_reads.select { |event| event.details[:name] == key }
    end

    # the value the most recent read of `name` resolved to
    def value_of(name)
      reads_for(name).last&.details&.dig(:value)
    end

    def to_a
      @events.map(&:to_h)
    end

    def each(&block)
      @events.each(&block)
    end

    include Enumerable

    def empty?
      @events.empty?
    end

    def size
      @events.size
    end
    alias_method :length, :size
  end

  # Return value of Calculator#evaluate_with_trace / Calculator#trace. Pairs
  # the computed value with the trace that explains how it was reached.
  class TracedResult
    attr_reader :value, :trace

    def initialize(value, trace)
      @value = value
      @trace = trace
    end

    # the IF / CASE decisions actually made during evaluation
    def branches
      trace.branches
    end

    # every identifier actually read, in order, with its resolved value
    def reads
      trace.identifier_reads
    end

    # operands and branches never evaluated because of short-circuiting
    def skipped
      trace.skipped
    end

    def to_h
      { value: value, trace: trace.to_a }
    end

    def ==(other)
      other.is_a?(TracedResult) &&
        other.value == value &&
        other.trace.to_a == trace.to_a
    end

    def inspect
      "#<#{self.class} value=#{value.inspect} events=#{trace.size}>"
    end
  end
end
