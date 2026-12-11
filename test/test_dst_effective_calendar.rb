require 'helper'

describe "DST-aware effective business calendar" do
  before do
    Time.zone = 'Eastern Time (US & Canada)'
  end

  def all_day_every_day
    work_hours = {}
    %i[sun mon tue wed thu fri sat].each do |day|
      work_hours[day] = ['00:00', '00:00']
    end
    BusinessTime::Config.work_hours = work_hours
  end

  it "keeps ordinary non-transition calculations on the same wall-clock convention" do
    start = Time.zone.parse('2024-01-15 09:35:00') # Monday, no DST transition
    deadline = 8.business_hours.after(start)
    expected = Time.zone.parse('2024-01-16 09:35:00')

    assert_equal expected, deadline
    assert_equal 28_800, start.business_time_until(deadline)
    assert_equal start, 8.business_hours.before(deadline)
  end

  it "counts the repeated wall hour when falling back across Sunday midnight" do
    all_day_every_day
    start = Time.zone.parse('2024-11-03 00:00:00')
    transition_day_end = Time.zone.parse('2024-11-04 00:00:00')
    deadline = 24.business_hours.after(start)
    expected_deadline = Time.zone.parse('2024-11-03 23:00:00')

    # The local Sunday duty interval contains 25 real hours because the
    # 01:00-02:00 wall hour occurs twice.
    assert_equal 90_000, start.business_time_until(transition_day_end)
    assert_equal expected_deadline, deadline
    assert_equal start.to_i + 86_400, deadline.to_i
    assert_equal 86_400, start.business_time_until(deadline)
    assert_equal start, 24.business_hours.before(deadline)
  end

  it "does not lose the skipped wall hour when springing forward" do
    all_day_every_day
    start = Time.zone.parse('2024-03-10 00:00:00')
    transition_day_end = Time.zone.parse('2024-03-11 00:00:00')
    deadline = 24.business_hours.after(start)
    expected_deadline = Time.zone.parse('2024-03-11 01:00:00')

    # The local Sunday duty interval contains only 23 real hours because
    # 02:00-03:00 does not exist.
    assert_equal 82_800, start.business_time_until(transition_day_end)
    assert_equal expected_deadline, deadline
    assert_equal 1_710_133_200, deadline.utc.to_i
    assert_equal start.to_i + 86_400, deadline.to_i
    assert_equal 86_400, start.business_time_until(deadline)
    assert_equal start, 24.business_hours.before(deadline)
  end

  it "respects an explicit offset in a TimeWithZone input" do
    Time.zone = 'UTC'
    all_day_every_day
    start = Time.zone.parse('2024-03-10 00:00:00 +0500')
    deadline = 24.business_hours.after(start)

    assert_equal start.to_i + 86_400, deadline.to_i
    assert_equal 86_400, start.business_time_until(deadline)
    assert_equal start, 24.business_hours.before(deadline)
  end

  it "treats a holiday as a temporary closure and rolls to the next interval" do
    all_day_every_day
    closure = Date.parse('2024-11-03')
    BusinessTime::Config.holidays << closure

    start = Time.zone.parse('2024-11-03 00:00:00')
    assert_equal Time.zone.parse('2024-11-04 00:00:00'), Time.roll_forward(start)

    deadline = 24.business_hours.after(start)
    assert_equal Time.zone.parse('2024-11-05 00:00:00'), deadline

    option_deadline = 24.business_hours.after(
      Time.zone.parse('2024-11-03 00:00:00'),
      holidays: [closure]
    )
    assert_equal Time.zone.parse('2024-11-05 00:00:00'), option_deadline
  end

  it "accounts for a long span through effective intervals without hourly iteration" do
    # Default Monday-Friday 09:00-17:00 configuration is restored by the
    # helper after every example; this example only needs the default.
    start = Time.zone.parse('2024-01-01 09:00:00') # Monday
    requested_hours = 10_000
    deadline = requested_hours.business_hours.after(start)

    assert_equal requested_hours * 3600, start.business_time_until(deadline)
    assert_equal start, requested_hours.business_hours.before(deadline)
  end

  it "supports an overnight duty interval crossing midnight" do
    BusinessTime::Config.work_hours = {
      sun: ['22:00', '02:00'],
      mon: ['09:00', '17:00']
    }

    start = Time.zone.parse('2024-01-07 22:00:00') # Sunday
    deadline = 4.business_hours.after(start)
    expected = Time.zone.parse('2024-01-08 02:00:00')

    assert_equal expected, deadline
    assert_equal 4 * 3600, start.business_time_until(deadline)
    assert_equal start, 4.business_hours.before(deadline)
  end
end
