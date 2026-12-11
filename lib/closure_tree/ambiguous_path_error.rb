# frozen_string_literal: true

module ClosureTree
  # Raised by +find_by_path+ when more than one node is an exact match for a
  # path. Legacy imports can leave multiple branches with the same display
  # names, and moves can make an old path reappear in another branch, so
  # silently choosing the first row is unsafe.
  class AmbiguousPathError < StandardError
    attr_reader :path, :matches

    alias nodes matches
    alias records matches

    def initialize(path, matches, message = nil)
      @path = path
      @matches = matches

      super(message || default_message)
    end

    def size
      matches.size
    end

    private

    def default_message
      segments = path.is_a?(Array) ? path : [path]
      names = segments.map do |segment|
        if segment.is_a?(Hash)
          segment['name'] || segment[:name] || segment.values.first
        else
          segment
        end
      end
      ids = matches.map { |match| match.respond_to?(:_ct_id) ? match._ct_id : match.id }
      "Ambiguous path #{names.inspect} matched #{matches.size} nodes (ids: #{ids.inspect})"
    end
  end
end
