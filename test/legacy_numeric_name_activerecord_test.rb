# frozen_string_literal: true

require 'test_helper'
require 'active_record'

# End-to-end ORM reconciliation for the integer -> numeric-string-name
# compatibility release. A real in-memory SQLite database (the same Rails
# abstraction used against MySQL/PostgreSQL) is exercised so physical
# persistence, public read/write semantics, scopes, bulk writes and
# concurrent updates are checked against actual rows rather than mocks.
ActiveRecord::Base.establish_connection(adapter: 'sqlite3', database: ':memory:')
ActiveRecord::Migration.verbose = false

ActiveRecord::Schema.define do
  create_table :work_orders, force: true do |t|
    t.integer :status, null: false, default: 1
    t.integer :lock_version, null: false, default: 0
    t.timestamps null: true
  end

  # Common queries must keep using the same database index level.
  add_index :work_orders, :status, name: 'index_work_orders_on_status'
end

class WorkOrder < ActiveRecord::Base
  extend Enumerize

  # Numeric-looking public names keep mapping onto the legacy integers, so no
  # table-wide backfill is required. The public name "2" stringifies to "2",
  # which collides with the legacy :review state's physical key (integer 2);
  # the two namespaces must stay distinct for reads and writes to reconcile.
  enumerize :status,
            in: { '1': 1, '2': 20, review: 2 },
            scope: true,
            default: '1'
end

class LegacyNumericNameActiveRecordTest < Minitest::Spec
  before do
    WorkOrder.delete_all
  end

  def raw_status(id)
    ActiveRecord::Base.connection.select_value(
      WorkOrder.unscoped.where(id: id).select(:status).to_sql
    )
  end

  describe 'legacy rows written as raw integers' do
    it 'reads an old review row (physical 2) without the numeric name hijacking it' do
      id = WorkOrder.connection.insert(
        "INSERT INTO work_orders (status, lock_version) VALUES (2, 0)"
      )

      order = WorkOrder.find(id)
      expect(order.status).must_equal 'review'
      expect(order.status.value).must_equal 2
      expect(raw_status(id)).must_equal 2
    end

    it 'reads every legacy integer back as its declared public state' do
      aggregate = { 1 => nil, 2 => nil, 20 => nil }
      aggregate.each_key do |physical|
        id = WorkOrder.connection.insert(
          "INSERT INTO work_orders (status, lock_version) VALUES (#{physical}, 0)"
        )
        aggregate[physical] = WorkOrder.find(id).status.to_s
      end

      expect(aggregate).must_equal(1 => '1', 2 => 'review', 20 => '2')
    end
  end

  describe 'numeric literals vs new names write identical rows' do
    it 'maps a string name and the matching legacy integer to the same row' do
      by_name = WorkOrder.create!(status: '2')
      by_integer = WorkOrder.create!(status: 20)

      expect(raw_status(by_name.id)).must_equal 20
      expect(raw_status(by_integer.id)).must_equal 20
      expect(by_name.status).must_equal '2'
      expect(by_integer.status).must_equal '2'
    end

    it 'does not let a numeric name hijack a distinct legacy integer code' do
      by_string_name = WorkOrder.create!(status: '2') # public name -> 20
      by_legacy_code = WorkOrder.create!(status: 2)   # legacy code -> review

      expect(raw_status(by_string_name.id)).must_equal 20
      expect(raw_status(by_legacy_code.id)).must_equal 2
      expect(by_string_name.status).must_equal '2'
      expect(by_legacy_code.status).must_equal 'review'
    end

    it 'serializes through the AR type to the physical integer and reads back' do
      type = WorkOrder.type_for_attribute('status')
      expect(type.serialize('2')).must_equal 20
      expect(type.serialize(2)).must_equal 2
      expect(type.serialize(:review)).must_equal 2
      expect(type.deserialize(2).to_s).must_equal 'review'
      expect(type.deserialize(20).to_s).must_equal '2'
    end
  end

  describe 'invalid and undeclared states' do
    it 'does not accept an unknown public name' do
      order = WorkOrder.new(status: '99')
      expect(order.status).must_be_nil
      expect(order).wont_be :valid?
    end

    it 'exposes an undeclared legacy physical value as nil without raising' do
      id = WorkOrder.connection.insert(
        "INSERT INTO work_orders (status, lock_version) VALUES (99, 0)"
      )

      expect(WorkOrder.find(id).status).must_be_nil
    end
  end

  describe 'scopes hit the indexed column with physical values' do
    before do
      @first = WorkOrder.create!(status: '1')
      @review = WorkOrder.create!(status: :review)
      @second = WorkOrder.create!(status: '2')
    end

    it 'filters by the numeric public name using its mapped physical integer' do
      sql = WorkOrder.with_status('2').to_sql
      expect(sql).must_include '"work_orders"."status"'
      expect(sql).must_include '20'
      expect(WorkOrder.with_status('2')).must_equal [@second]
    end

    it 'keeps the shadowed review state reachable through its own scope value' do
      expect(WorkOrder.with_status(:review)).must_equal [@review]
      expect(WorkOrder.with_status(2)).must_equal [@review]
    end

    it 'accepts the legacy integer through the scope as well' do
      expect(WorkOrder.with_status(20)).must_equal [@second]
      expect(WorkOrder.without_status('1').to_set)
        .must_equal [@review, @second].to_set
    end

    it 'is served by the status index' do
      result = ActiveRecord::Base.connection.exec_query(
        "EXPLAIN QUERY PLAN #{WorkOrder.with_status('2').to_sql}"
      )
      plan = result.rows.map(&:last).join(' ')
      expect(plan).must_include 'index_work_orders_on_status'
    end
  end

  describe 'bulk writes without per-row declaration reload' do
    before do
      @orders = Array.new(3) { WorkOrder.create!(status: '1') }
    end

    it 'update_all maps the public name once and touches every row' do
      WorkOrder.update_all(status: '2')

      @orders.each do |order|
        expect(raw_status(order.id)).must_equal 20
      end

      reloaded = WorkOrder.where(id: @orders.map(&:id)).order(:id).to_a
      expect(reloaded.map { |o| o.status.to_s }).must_equal %w[2 2 2]
    end
  end

  describe 'concurrent updates' do
    it 'uses optimistic locking so a stale writer cannot clobber a newer state' do
      order = WorkOrder.create!(status: '1')

      alice = WorkOrder.find(order.id)
      bob = WorkOrder.find(order.id)

      alice.update!(status: '2')
      expect(raw_status(order.id)).must_equal 20

      expect do
        bob.update!(status: :review)
      end.must_raise ActiveRecord::StaleObjectError

      expect(raw_status(order.id)).must_equal 20
      expect(WorkOrder.find(order.id).status).must_equal '2'
    end

    it 'serializes two writers through a conditional physical-value update' do
      order = WorkOrder.create!(status: '1')

      first = WorkOrder.where(id: order.id, status: 1).update_all(status: 20)
      second = WorkOrder.where(id: order.id, status: 1).update_all(status: 2)

      expect(first).must_equal 1
      expect(second).must_equal 0
      expect(raw_status(order.id)).must_equal 20
      expect(WorkOrder.find(order.id).status).must_equal '2'
    end
  end

  describe 'batch loading does not reload declarations per row' do
    it 'resolves every row from one query and one shared attribute object' do
      WorkOrder.create!(status: '1')
      WorkOrder.create!(status: :review)
      WorkOrder.create!(status: '2')

      attribute = WorkOrder.enumerized_attributes[:status]
      loaded = WorkOrder.order(:id).to_a

      expect(loaded.size).must_equal 3
      expect(loaded.map { |o| o.status.to_s }).must_equal %w[1 review 2]
      loaded.each do |record|
        expect(record.class.enumerized_attributes[:status]).must_equal attribute
      end
    end
  end
end
