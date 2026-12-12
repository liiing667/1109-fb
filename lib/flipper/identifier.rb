module Flipper
  # A default implementation of `#flipper_id` for actors.
  #
  #   class User < Struct.new(:id)
  #     include Flipper::Identifier
  #   end
  #
  #   user = User.new(99)
  #   Flipper.enable :some_feature, user
  #   Flipper.enabled? :some_feature, user #=> true
  #
  module Identifier
    def flipper_id
      "#{self.class.name};#{id}"
    end

    # Public: The identifiers this actor was previously known by, if any.
    #
    # Override when an actor's identifier can change over time (for
    # example a temporary card number that is later replaced by a
    # formally registered one) so consent recorded under a former
    # identifier still counts for the same actor.
    def previous_flipper_ids
      []
    end
  end
end
