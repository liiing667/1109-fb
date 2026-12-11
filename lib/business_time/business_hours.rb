module BusinessTime

  class BusinessHours
    include Comparable
    attr_reader :hours

    def initialize(hours, options={})
      @hours = hours
    end

    def <=>(other)
      if other.class != self.class
        raise ArgumentError.new("#{self.class.to_s} can't be compared with #{other.class.to_s}")
      end
      self.hours <=> other.hours
    end
    
    def ago(options={})
      Time.zone ? before(Time.zone.now, options) : before(Time.now, options)
    end

    def from_now(options={})
      Time.zone ?  after(Time.zone.now, options) : after(Time.now, options)
    end

    def after(time, options={})
      non_negative_hours? ? calculate_after(time, @hours, options) : calculate_before(time, -@hours, options)
    end
    alias_method :since, :after

    def before(time, options={})
      non_negative_hours? ? calculate_before(time, @hours, options) : calculate_after(time, -@hours, options)
    end

    private

    def non_negative_hours?
      @hours >= 0
    end

    def calculate_after(time, hours, options={})
      anchor = Time.roll_forward(time, options)
      BusinessTime::Calendar.advance(anchor, hours * 3600, :forward, options)
    end

    def calculate_before(time, hours, options={})
      anchor = Time.roll_backward(time, options)
      BusinessTime::Calendar.advance(anchor, hours * 3600, :backward, options)
    end
  end
end
