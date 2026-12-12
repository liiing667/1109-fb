#!/usr/bin/env ruby
# frozen_string_literal: true

# End-to-end reconciliation for the guide-tour identity scenario.
#
# Run with: bundle exec ruby examples/guide_tour_identity_reconciliation.rb

$LOAD_PATH.unshift(File.expand_path('../lib', __dir__))

require 'pp'
require 'flipper'
require 'flipper/guide_tour'

flipper = Flipper.new(Flipper::Adapters::Memory.new)
book = Flipper::GuideTour::RegistrationBook.new
reconciler = Flipper::GuideTour::Reconciler.new(flipper, book)

visitor_a = 'visitor-42'
visitor_b = 'visitor-88'
matinee = 'tour-matinee'
evening = 'tour-evening'
workshop = 'tour-workshop'
start = Time.utc(2026, 12, 12, 8, 0, 0)

# Old on-site card pilot, duplicate retry, then formal registration.
book.register(
  submission_id: 'registration-a-card-1',
  visitor_id: visitor_a,
  name: 'Lin Xia',
  identifier: 'card-7',
  kind: :onsite_card,
  submitted_at: start
)
book.register(
  submission_id: 'registration-a-card-1',
  visitor_id: visitor_a,
  identifier: 'card-7',
  kind: :onsite_card,
  submitted_at: start
)
reconciler.record_consent(matinee, identifier: 'card-7')
reconciler.record_consent(matinee, identifier: 'card-7')

book.register(
  submission_id: 'registration-a-formal',
  visitor_id: visitor_a,
  identifier: visitor_a,
  kind: :formal_number,
  submitted_at: start + 3_600
)
reconciler.record_consent(matinee, identifier: visitor_a)

# Replacement card and recycling of the old short number to visitor B.
book.replace_card(
  visitor_id: visitor_a,
  old_value: 'card-7',
  new_value: 'card-9',
  issued_at: start + 7_200
)
book.reissue_identifier(
  value: 'card-7',
  from_visitor_id: visitor_a,
  to_visitor_id: visitor_b,
  issued_at: start + 10_800
)
book.register(
  submission_id: 'registration-b-formal',
  visitor_id: visitor_b,
  identifier: visitor_b,
  kind: :formal_number,
  submitted_at: start + 11_000
)

reconciler.record_consent(evening, identifier: 'card-9')
reconciler.record_consent(workshop, identifier: visitor_b)

report = reconciler.reconcile(
  visitor_ids: [visitor_a],
  session_ids: [matinee, evening]
)

puts '== Reconciliation report =='
pp report.to_h

raise 'matinee should be affected' unless report.affected_session_ids.include?(matinee)
raise 'evening should be affected' unless report.affected_session_ids.include?(evening)
incident = report.incidents.find { |item| item.identifier == 'card-7' }
raise 'card-7 reuse incident was not explained' unless incident
raise 'card-7 should show visitor A as historical owner' unless incident.historical_subject_id == visitor_a
raise 'card-7 should show visitor B as current owner' unless incident.current_subject_id == visitor_b

withdrawal = reconciler.withdraw(matinee, visitor_a)
puts "\n== Single-session withdrawal =="
pp withdrawal.to_h

raise 'old card consent was not removed' unless withdrawal.removed_values.include?('card-7')
raise 'formal number consent was not removed' unless withdrawal.removed_values.include?(visitor_a)
raise 'other session consent was removed' unless flipper.enabled?(
  evening,
  book.visitor(visitor_a).actor
)
raise 'other visitor session consent was removed' unless flipper.enabled?(
  workshop,
  Flipper::Actor.new(visitor_b)
)

# A normal direct registration still records only the current identifier.
book.register(
  submission_id: 'registration-direct-99',
  visitor_id: 'visitor-99',
  identifier: 'visitor-99',
  kind: :formal_number
)
reconciler.record_consent('tour-direct', 'visitor-99')
unless flipper.enabled?('tour-direct', Flipper::Actor.new('visitor-99'))
  raise 'normal direct registration failed'
end

puts "\nGuide-tour identity reconciliation OK"
