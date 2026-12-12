# Simple class for turning a flipper_id into an actor that can be based
# to Flipper::Feature#enabled?.
module Flipper
  class Actor
    attr_reader :flipper_id, :flipper_properties, :previous_flipper_ids

    # Unknown keywords are merged into flipper_properties so calls that
    # passed properties as bare keywords keep working exactly as before.
    def initialize(flipper_id, flipper_properties = {}, **kwargs)
      @flipper_id = flipper_id
      @previous_flipper_ids = Array(kwargs.delete(:previous_flipper_ids)).compact.map(&:to_s)
      @flipper_properties = kwargs.empty? ? flipper_properties : (flipper_properties || {}).merge(kwargs)
    end

    # Public: All the identifiers that resolve to this actor. The current
    # flipper_id comes first, followed by every identifier the actor was
    # previously known by (for example an on-site card number that was
    # later replaced by a formally registered one).
    #
    # Enablement is always recorded against the identifier presented at
    # the time, so this list is what lets a check explain who the actor
    # was then and who they are now.
    def flipper_ids
      ([flipper_id.to_s] + previous_flipper_ids).uniq
    end

    # Public: Change the actor's identifier (a card or number change).
    # The outgoing identifier is remembered in previous_flipper_ids so
    # consent recorded under it still counts for this actor.
    def flipper_id=(new_id)
      @previous_flipper_ids << flipper_id.to_s
      @previous_flipper_ids.delete(new_id.to_s)
      @previous_flipper_ids.uniq!
      @flipper_id = new_id
    end

    def eql?(other)
      self.class.eql?(other.class) &&
        @flipper_id == other.flipper_id &&
        @flipper_properties == other.flipper_properties
    end
    alias_method :==, :eql?

    def hash
      flipper_id.hash
    end
  end
end
