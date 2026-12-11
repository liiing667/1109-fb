# Demonstrates the exhibition-hall joint-tour pilot through its real entry
# points. Run with: bundle exec ruby examples/pilot_joint_tour.rb

require 'flipper/pilot'

flipper = Flipper.new(Flipper::Adapters::Memory.new)
dispatcher = Flipper::Pilot::Dispatcher.new
pilot = Flipper::Pilot::Service.new(
  flipper: flipper,
  feature_name: :joint_tour_pilot,
  dispatcher: dispatcher
)

morning = "2026-12-12/morning"
guide_a = Flipper::Actor.new("Guide;1")
guide_b = Flipper::Actor.new("Guide;2")
guide_c = Flipper::Actor.new("Guide;3")

# The flag records who currently holds the qualification.
flipper.enable_actor :joint_tour_pilot, guide_a
flipper.enable_actor :joint_tour_pilot, guide_b

# The pilot knows the confirmed duty combination for the morning shift.
pilot.confirm_combo(morning, [guide_a, guide_b])

# 1. A confirmed combo whose members both currently qualify -> approved and
#    dispatched to the business side.
ok = pilot.process(
  Flipper::Pilot::TourRequest.new(id: "WO-1", kind: :joint, shift: morning,
                                  participants: [guide_a, guide_b])
)
puts "confirmed combo: #{ok.status} (dispatched=#{dispatcher.dispatched?('WO-1')})"

# 2. An ordinary single-person task keeps the original single-actor path.
solo = pilot.process(
  Flipper::Pilot::TourRequest.new(id: "WO-2", kind: :single, shift: morning,
                                  participants: [guide_a])
)
puts "single task:      #{solo.status}"

# 3. A qualification is revoked after the application window opened. A new
#    request is evaluated against the live flag and current combos.
flipper.disable_actor :joint_tour_pilot, guide_b
revoked = pilot.process(
  Flipper::Pilot::TourRequest.new(id: "WO-3", kind: :joint, shift: morning,
                                  participants: [guide_a, guide_b])
)
puts "after revocation: #{revoked.status} (#{revoked.reason}), dispatched=#{dispatcher.dispatched?('WO-3')}"

# 4. Rejected work orders never reach the business side, and reprocessing an
#    id does not create a second dispatch.
again = pilot.process(
  Flipper::Pilot::TourRequest.new(id: "WO-3", kind: :joint, shift: morning,
                                  participants: [guide_a, guide_b])
)
puts "idempotent retry: #{again.status}, total dispatches=#{dispatcher.dispatches.size}"

# guide_c is only enabled on another shift, never as part of this combo.
flipper.enable_actor :joint_tour_pilot, guide_c
wrong_shift = pilot.process(
  Flipper::Pilot::TourRequest.new(id: "WO-4", kind: :joint, shift: morning,
                                  participants: [guide_a, guide_c])
)
puts "other shift:      #{wrong_shift.status} (#{wrong_shift.reason})"
