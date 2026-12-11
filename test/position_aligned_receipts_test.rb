# frozen_string_literal: true

require File.expand_path("../test_helper", __FILE__)

class TrainingReceiptRecord < ActiveRecord::Base
  self.table_name = "training_receipt_records"
  self.primary_key = "internal_number"
end

class PositionAlignedReceiptsTest < ActiveSupport::TestCase
  COLUMNS = %w[external_code course_code participant_name].freeze
  IDENTITY = %w[external_code course_code].freeze

  setup do
    skip "The receipt acceptance harness uses the in-memory SQLite adapter" unless
      ActiveRecord::Base.connection.adapter_name.match?(/sqlite/i)

    connection = ActiveRecord::Base.connection
    connection.execute("DROP TABLE IF EXISTS training_receipt_records")
    connection.execute(<<~SQL)
      CREATE TABLE training_receipt_records (
        internal_number INTEGER PRIMARY KEY AUTOINCREMENT,
        external_code VARCHAR(64) NOT NULL,
        course_code VARCHAR(64) NOT NULL,
        participant_name VARCHAR(128)
      )
    SQL
    connection.add_index(
      :training_receipt_records,
      IDENTITY,
      unique: true,
      name: "idx_training_receipt_identity"
    )
  end

  teardown do
    ActiveRecord::Base.connection.execute("DROP TABLE IF EXISTS training_receipt_records")
  end

  test "positions receipts by original file order when one external code spans courses" do
    rows = [
      %w[EXT-1 COURSE-A Alice],
      %w[EXT-1 COURSE-B Bob],
      %w[EXT-2 COURSE-A Carol],
      %w[EXT-3 COURSE-C Dave]
    ]

    result = TrainingReceiptRecord.import_receipts(
      COLUMNS,
      rows,
      validate: false,
      receipt_key: IDENTITY,
      read_back_batch_size: 2
    )

    assert_equal rows.size, result.receipts.size
    result.receipts.each_with_index do |receipt, index|
      assert_equal index, receipt.position
      assert_equal :confirmed, receipt.status, receipt.reason
      assert_equal receipt.number, receipt.id

      record = TrainingReceiptRecord.find(receipt.number)
      assert_equal rows[index][0], record.external_code
      assert_equal rows[index][1], record.course_code
      assert_equal rows[index][2], record.participant_name
    end

    assert_equal [1, 2, 3, 4], result.receipts.map(&:number)
    assert_equal [1, 2, 3, 4], result.aligned_ids
    assert_equal "Alice", TrainingReceiptRecord.find(result.receipts[0].number).participant_name
    assert_equal "Bob", TrainingReceiptRecord.find(result.receipts[1].number).participant_name
  end

  test "reconciles existing rows and drivers that return no inserted ids" do
    TrainingReceiptRecord.create!(
      internal_number: 100,
      external_code: "EXT-1",
      course_code: "COURSE-A",
      participant_name: "Old Alice"
    )
    rows = [
      %w[EXT-1 COURSE-A Updated Alice],
      %w[EXT-1 COURSE-B Bob]
    ]

    result = TrainingReceiptRecord.import_receipts(
      COLUMNS,
      rows,
      validate: false,
      receipt_key: IDENTITY,
      on_duplicate_key_update: [:participant_name],
      conflict_target: IDENTITY
    )

    assert_equal [], result.ids
    receipts = result.receipts.index_by(&:position)

    assert_equal :confirmed, receipts[0].status, receipts[0].reason
    assert_equal 100, receipts[0].number
    assert_equal "Updated Alice", TrainingReceiptRecord.find(100).participant_name

    assert_equal :confirmed, receipts[1].status, receipts[1].reason
    assert_operator receipts[1].number, :>, 100
    assert_equal "Bob", TrainingReceiptRecord.find(receipts[1].number).participant_name
  end

  test "groups identity read-backs instead of querying once per row" do
    rows = 8.times.map { |index| ["EXT-#{index}", "COURSE-A", "Person #{index}"] }
    queries = capture_receipt_queries do
      TrainingReceiptRecord.import_receipts(
        COLUMNS,
        rows,
        validate: false,
        receipt_key: IDENTITY,
        read_back_batch_size: 3
      )
    end

    result = queries.last
    assert result.receipts.all?(&:confirmed?)
    assert_equal 3, queries.first.size # ceil(8 / 3)
  end

  test "reports a rolled-back transaction failure without assigning numbers" do
    rows = [
      %w[EXT-OK COURSE-A Ok],
      [nil, "COURSE-A", "Missing external code"],
      %w[EXT-LATE COURSE-B Late]
    ]

    result = TrainingReceiptRecord.transaction do
      TrainingReceiptRecord.import_receipts(
        COLUMNS,
        rows,
        validate: false,
        receipt_key: IDENTITY
      )
    end

    assert_kind_of ActiveRecord::StatementInvalid, result.error
    assert_equal rows.size, result.receipts.size
    assert result.receipts.all?(&:failed?)
    assert_nil result.receipts.first.number
    assert_equal 0, TrainingReceiptRecord.count
  end

  test "the receipt option preserves the default raising transaction behavior" do
    rows = [
      %w[EXT-OK COURSE-A Ok],
      [nil, "COURSE-A", "Missing external code"]
    ]

    assert_raises(ActiveRecord::StatementInvalid) do
      TrainingReceiptRecord.transaction do
        TrainingReceiptRecord.import(
          COLUMNS,
          rows,
          validate: false,
          receipt_key: IDENTITY
        )
      end
    end

    assert_equal 0, TrainingReceiptRecord.count
  end

  test "the ordinary import path remains receipt-free and unchanged" do
    rows = [%w[EXT-DEFAULT COURSE-A Default]]
    result = TrainingReceiptRecord.import(COLUMNS, rows, validate: false)

    assert_nil result.receipts
    assert_equal 1, TrainingReceiptRecord.count
    assert_equal "Default", TrainingReceiptRecord.first.participant_name
  end

  test "the receipts option attaches position-aligned receipts to an ordinary import result" do
    rows = [%w[EXT-OPTION COURSE-A Option]]
    result = TrainingReceiptRecord.import(
      COLUMNS,
      rows,
      validate: false,
      receipts: { key: IDENTITY }
    )

    assert_equal 1, result.receipts.size
    assert_equal 0, result.receipts.first.position
    assert_equal :confirmed, result.receipts.first.status
    record = TrainingReceiptRecord.find(result.receipts.first.number)
    assert_equal "EXT-OPTION", record.external_code
    assert_equal "COURSE-A", record.course_code
    assert_equal "Option", record.participant_name
  end

  test "reconciles ten thousand rows with bounded grouped queries" do
    rows = Array.new(10_000) do |index|
      ["EXT-%05d" % index, "COURSE-%d" % (index % 25), "Person #{index}"]
    end

    queries, result = capture_receipt_queries do
      TrainingReceiptRecord.import_receipts(
        COLUMNS,
        rows,
        validate: false,
        receipt_key: IDENTITY,
        read_back_batch_size: 500
      )
    end

    assert_equal 10_000, result.receipts.size
    assert result.receipts.all?(&:confirmed?)
    assert_equal 20, queries.size # ceil(10_000 / 500)

    [0, 1, 4_999, 5_000, 9_999].each do |index|
      receipt = result.receipts[index]
      record = TrainingReceiptRecord.find(receipt.number)
      assert_equal rows[index][0], record.external_code
      assert_equal rows[index][1], record.course_code
      assert_equal rows[index][2], record.participant_name
    end
  end

  private

  def capture_receipt_queries
    queries = []
    subscription = ActiveSupport::Notifications.subscribe("sql.active_record") do |_name, _start, _finish, _id, payload|
      sql = payload[:sql].to_s
      if sql.include?("training_receipt_records") && sql.include?("IN (")
        queries << sql
      end
    end

    result = yield
    [queries, result]
  ensure
    ActiveSupport::Notifications.unsubscribe(subscription)
  end
end
