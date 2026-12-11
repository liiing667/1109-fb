#!/usr/bin/env ruby
# frozen_string_literal: true

# Replays the canonical paused-case/notification audit described in the task.
# Run with:
#   bundle exec ruby examples/pause_case_replay.rb

require_relative '../lib/business_time'

result = BusinessTime::Pause::CanonicalReplay.run
audit = result[:audit]
target = audit[:target_report]
replay = audit[:notification_replay]
restart = BusinessTime::Pause::CanonicalReplay.restarted_build

def row(label, value)
  format('%-42s %s', label, value)
end

puts 'BusinessTime pause/calendar/notification replay'
puts '=' * 78
puts row('Target case', target['case_id'])
puts row('Acceptance calendar snapshot', target['calendar_version_id'])
puts row('Accepted at', target['accepted_at'])
puts row('Original promised deadline', target['original_promised_deadline_at'])
puts row('Logical pause rounds', target['logical_pause_rounds'].join(', '))
puts row('Pause records', target['pause_ids'].join(', '))
puts row('Raw pause duration', "#{target['pause_record_duration_seconds'] / 3600}h")
puts row('Merged pause duration', "#{target['merged_pause_duration_seconds'] / 3600}h")
puts row('Repeated overlap removed', "#{target['overlapping_repeated_seconds'] / 3600}h")
puts row('Other-case pause excluded', target['other_case_pause_ids_excluded'].join(', '))
puts row('Completed work', "#{target['completed_work_seconds'] / 3600}h")
puts row('Remaining work after resume', "#{target['remaining_work_seconds'] / 3600}h")
puts row('Resumed at', target['resumed_at'])
puts row('Reconciled effective deadline', target['pause_adjusted_deadline_at'])
puts row('Resume projection deadline', target['resume_projected_deadline_at'])
puts row('Restart deadline stable',
         restart[:report]['pause_adjusted_deadline_epoch'] == target['pause_adjusted_deadline_epoch'])

puts '-' * 78
puts 'Notification replay'
replay['events'].each do |event|
  puts format('%-28s %-9s %-25s -> %-18s %s',
               event['id'], event['kind'], event['sent_at'],
               event['reconciliation_status'], event['reason'])
end
puts row('Final valid notification', replay['final_notification'] && replay['final_notification']['id'])

puts '-' * 78
puts 'Checks'
result[:checks].each do |name, ok|
  puts "#{ok ? 'PASS' : 'FAIL'}  #{name}"
end

exit(result[:passed] ? 0 : 1)
