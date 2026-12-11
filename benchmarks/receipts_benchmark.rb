# frozen_string_literal: true

# Standalone SQLite throughput check for position-aligned receipts.
#
#   ruby benchmarks/receipts_benchmark.rb --rows=10000
#
# It compares the ordinary column/values import with the opt-in receipt path.
# The receipt path uses grouped identity read-backs (one SELECT per group),
# never one query per row.

require "benchmark"
require "optparse"
require "json"

begin
  require "bundler/setup"
rescue LoadError
  # The script can still run when ActiveRecord and sqlite3 are already on the
  # Ruby load path.
end

require "active_record"
require "sqlite3"

$LOAD_PATH.unshift(File.expand_path("../lib", __dir__))
require "activerecord-import"

rows_count = 10_000
group_size = 500
OptionParser.new do |parser|
  parser.on("--rows=N", Integer) { |value| rows_count = value }
  parser.on("--group-size=N", Integer) { |value| group_size = value }
end.parse!(ARGV)

ActiveRecord::Base.establish_connection(adapter: "sqlite3", database: ":memory:")

[
  [:receipt_baseline_records, "baseline"],
  [:receipt_report_records, "report"]
].each do |table_name, _label|
  ActiveRecord::Base.connection.execute(<<~SQL)
    CREATE TABLE #{table_name} (
      internal_number INTEGER PRIMARY KEY AUTOINCREMENT,
      external_code VARCHAR(64) NOT NULL,
      course_code VARCHAR(64) NOT NULL,
      participant_name VARCHAR(128)
    )
  SQL
  ActiveRecord::Base.connection.add_index(
    table_name,
    [:external_code, :course_code],
    unique: true,
    name: "#{table_name}_identity_idx"
  )
end

baseline_model = Class.new(ActiveRecord::Base) do
  self.table_name = "receipt_baseline_records"
  self.primary_key = "internal_number"
end

report_model = Class.new(ActiveRecord::Base) do
  self.table_name = "receipt_report_records"
  self.primary_key = "internal_number"
end

columns = %w[external_code course_code participant_name]
rows = Array.new(rows_count) do |index|
  ["EXT-%05d" % index, "COURSE-%d" % (index % 25), "Person #{index}"]
end

receipt_selects = 0
subscription = ActiveSupport::Notifications.subscribe("sql.active_record") do |_name, _start, _finish, _id, payload|
  sql = payload[:sql].to_s
  receipt_selects += 1 if sql.include?("receipt_report_records") && sql.include?("IN (")
end

baseline_seconds = Benchmark.realtime do
  baseline_model.import(columns, rows, validate: false, timestamps: false)
end

receipt_seconds = Benchmark.realtime do
  report_model.import_receipts(
    columns,
    rows,
    validate: false,
    timestamps: false,
    receipt_key: %w[external_code course_code],
    read_back_batch_size: group_size
  )
end

ActiveSupport::Notifications.unsubscribe(subscription)

report_result = report_model.connection_pool.with_connection do |connection|
  # The last import result is not retained by the benchmark block; query the
  # database directly to verify the grouped reconciliation wrote all rows.
  connection.select_value("SELECT COUNT(*) FROM receipt_report_records")
end

ratio = baseline_seconds / receipt_seconds
throughput_ratio = receipt_seconds / baseline_seconds
expected_groups = (rows_count.to_f / group_size).ceil

puts({
  rows: rows_count,
  baseline_seconds: baseline_seconds.round(4),
  receipt_seconds: receipt_seconds.round(4),
  receipt_overhead_ratio: throughput_ratio.round(4),
  receipt_throughput_relative_to_baseline: ratio.round(4),
  grouped_select_queries: receipt_selects,
  expected_grouped_select_queries: expected_groups,
  database_rows: report_result
}.to_json)

if report_result != rows_count || receipt_selects > expected_groups
  warn "Receipt benchmark verification failed."
  exit 1
end

if ratio < 0.9
  warn "Receipt throughput is below 90% of the ordinary import baseline."
  exit 2
end
