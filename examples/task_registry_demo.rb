# frozen_string_literal: true

# Outbound-check scenario: several warehouse sites are checked at once.
# Run with: bundle exec ruby examples/task_registry_demo.rb

require_relative "../lib/dry-monads"
require "dry/monads/all"

registry = Dry::Monads::TaskRegistry.new(capacity: 2)

# Site A finishes early with a business value.
registry.register(:site_a) { "site-a: 42 pieces" }

# Site B finishes late and fails. Its failure must not erase A's value.
registry.register(:site_b) do
  sleep 0.05
  raise "site-b: stock mismatch"
end

# A third site is queued; the user cancels the round before it runs.
registry.register(:site_c) { "never runs" }
registry.cancel(:site_c)

puts "application order : #{registry.keys.inspect}"
puts "live statuses      : #{registry.statuses.inspect}"

registry.wait_all

puts "final statuses     : #{registry.statuses.inspect}"
puts "all results        : #{registry.results.inspect}"

# Re-reading terminal slots never re-runs the warehouse work.
3.times { registry.result(:site_a) }
puts "site_a stays readable: #{registry.result(:site_a).inspect}"
puts "site_b failure kept  : #{registry.result(:site_b).inspect}"
puts "site_c cancelled     : #{registry.result(:site_c).inspect}"
