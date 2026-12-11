# frozen_string_literal: true
require 'helper'

# Two public material directories can independently issue Global IDs with the
# same class name and numeric id. These tests use separate locators and
# in-memory catalogs to pin down source isolation, ordering and recovery.
class CatalogRecord
  attr_reader :id, :source

  def initialize(id, source = nil)
    @id = id.to_s
    @source = source
  end

  def self.primary_key
    :id
  end

  def ==(other)
    other.is_a?(self.class) && id == other.id && source == other.source
  end
end

class CatalogMaterial < CatalogRecord; end
class CatalogDocument < CatalogRecord; end

class CatalogDirectoryLocator < GlobalID::Locator::BaseLocator
  class CatalogUnavailable < StandardError; end

  attr_reader :batch_calls
  attr_accessor :unavailable

  def initialize(records_by_id)
    @records_by_id = records_by_id
    @batch_calls = []
    @unavailable = false
  end

  def locate(gid, _options = {})
    raise CatalogUnavailable, 'catalog directory is temporarily unavailable' if @unavailable

    @records_by_id[gid.model_id.to_s]
  end

  def locate_many(gids, options = {})
    ids = gids.map { |gid| gid.model_id.to_s }
    @batch_calls << ids
    raise CatalogUnavailable, 'catalog directory is temporarily unavailable' if @unavailable

    records = ids.map { |id| @records_by_id[id] }
    if options[:ignore_missing]
      records.compact
    else
      ids.zip(records).map { |id, record| record || raise("missing catalog item #{id}") }
    end
  end
end

class CountingCatalogLocator < GlobalID::Locator::BaseLocator
  attr_reader :round_trips, :query_groups

  def initialize(records_by_model)
    @records_by_model = records_by_model
    @round_trips = 0
    @query_groups = []
  end

  def model_class(gid)
    Object.const_get(gid.model_name)
  rescue NameError
    CatalogMaterial
  end

  private
    def find_records(model_class, ids, _options)
      @round_trips += 1
      @query_groups << [model_class.name, ids.dup]
      ids.filter_map { |id| @records_by_model[model_class]&.[](id.to_s) }
    end
end

class MultiAppCatalogLocatorTest < ActiveSupport::TestCase
  setup do
    @old_locators = GlobalID::Locator.instance_variable_get(:@locators)
    GlobalID::Locator.instance_variable_set(:@locators, {})

    @material_a_1 = CatalogMaterial.new('1', 'catalog_a')
    @material_a_2 = CatalogMaterial.new('2', 'catalog_a')
    @material_a_shared = CatalogMaterial.new('shared', 'catalog_a')
    @material_b_1 = CatalogMaterial.new('1', 'catalog_b')
    @material_b_2 = CatalogMaterial.new('2', 'catalog_b')
    @material_b_999 = CatalogMaterial.new('999', 'catalog_b')

    @records_a = {
      '1' => @material_a_1,
      '2' => @material_a_2,
      'shared' => @material_a_shared
    }
    @records_b = {
      '1' => @material_b_1,
      '2' => @material_b_2,
      '999' => @material_b_999
    }

    @locator_a = CatalogDirectoryLocator.new(@records_a)
    @locator_b = CatalogDirectoryLocator.new(@records_b)
    GlobalID::Locator.use :catalog_a, @locator_a
    GlobalID::Locator.use :catalog_b, @locator_b
  end

  teardown do
    GlobalID::Locator.instance_variable_set(:@locators, @old_locators)
  end

  test 'identical class and id spaces stay isolated while original order is preserved' do
    gids = [
      catalog_gid('catalog_a', '1'),
      catalog_gid('catalog_b', '1'),
      catalog_gid('catalog_a', '2'),
      catalog_gid('catalog_b', '2'),
      catalog_gid('catalog_a', '1')
    ]

    report = GlobalID::Locator.locate_many_with_status(gids)

    assert_equal %i[found found found found found], report.statuses
    assert_equal [@material_a_1, @material_b_1, @material_a_2, @material_b_2, @material_a_1],
                 report.records
    assert_equal %w[catalog_a catalog_b catalog_a catalog_b catalog_a], report.map(&:app)
    assert report[0].record.equal?(report[4].record), 'duplicate GID should reuse one resolved record'

    assert_equal [['1', '2']], @locator_a.batch_calls
    assert_equal [['1', '2']], @locator_b.batch_calls

    assert_equal %w[catalog_a catalog_b], report.by_app.keys
    assert_equal [@material_a_1, @material_a_2, @material_a_1],
                 report.by_app['catalog_a'].map(&:record)
    assert_equal [@material_b_1, @material_b_2],
                 report.by_app['catalog_b'].map(&:record)
  end

  test 'same numeric identifier can be missing in one directory and found in another' do
    gids = [
      catalog_gid('catalog_a', '999'),
      catalog_gid('catalog_b', '999'),
      catalog_gid('catalog_a', 'shared'),
      catalog_gid('catalog_b', 'shared')
    ]

    report = GlobalID::Locator.locate_many_with_status(gids)

    assert_equal %i[missing found found missing], report.statuses
    assert_nil report[0].record
    assert_equal @material_b_999, report[1].record
    assert_equal @material_a_shared, report[2].record
    assert_nil report[3].record

    assert_equal(
      { found: 2, missing: 2, unknown: 0, invalid: 0, disallowed: 0 },
      report.summary
    )
    assert_equal [['999', 'shared']], @locator_a.batch_calls
    assert_equal [['999', 'shared']], @locator_b.batch_calls
  end

  test 'invalid inputs are reported at their original positions and never reach a directory' do
    gids = [
      nil,
      '',
      'not-a-gid',
      'http://catalog_a/CatalogMaterial/1',
      'gid://catalog_a/CatalogMaterial',
      catalog_gid('catalog_a', '1')
    ]

    report = GlobalID::Locator.locate_many_with_status(gids)

    assert_equal %i[invalid invalid invalid invalid invalid found], report.statuses
    assert_equal 5, report.invalid_entries.size
    assert_nil report[0].gid
    assert_kind_of StandardError, report[2].error
    assert_equal @material_a_1, report[5].record
    assert_equal [['1']], @locator_a.batch_calls
    assert_equal [], @locator_b.batch_calls
  end

  test 'one unavailable directory is unknown without marking the healthy directory missing' do
    gids = [
      catalog_gid('catalog_a', '1'),
      catalog_gid('catalog_b', '1'),
      catalog_gid('catalog_a', '2'),
      catalog_gid('catalog_b', 'gone')
    ]
    @locator_b.unavailable = true

    report = GlobalID::Locator.locate_many_with_status(gids)

    assert_equal %i[found unknown found unknown], report.statuses
    assert_equal @material_a_1, report[0].record
    assert_equal @material_a_2, report[2].record
    assert_equal %w[catalog_b catalog_b], report.unknown_entries.map(&:app)
    assert_kind_of GlobalID::Locator::RecordUnavailable, report[1].error
    assert_kind_of GlobalID::Locator::RecordUnavailable, report[3].error
    assert_equal [['1', '2']], @locator_a.batch_calls
    assert_includes @locator_b.batch_calls, %w[1 gone]

    @locator_b.unavailable = false
    recovered = report.retry_unknown!

    assert_same report, recovered
    assert_equal %i[found found found missing], report.statuses
    assert_equal @material_b_1, report[1].record
    assert_equal :missing, report[3].status
    assert_nil report[3].error

    # The targeted recovery only revisits unknown B entries; healthy A stays
    # resolved and is not queried again.
    assert_equal [['1', '2']], @locator_a.batch_calls
    assert_includes @locator_b.batch_calls, %w[1 gone]
    assert_equal({ found: 3, missing: 1, unknown: 0, invalid: 0, disallowed: 0 },
                 report.summary)
  end

  test 'a fresh recheck after recovery also restores the source states' do
    gids = [catalog_gid('catalog_b', '1'), catalog_gid('catalog_b', 'gone')]
    @locator_b.unavailable = true

    first = GlobalID::Locator.locate_many_with_status(gids)
    assert_equal %i[unknown unknown], first.statuses

    @locator_b.unavailable = false
    second = GlobalID::Locator.locate_many_with_status(gids)

    assert_equal %i[found missing], second.statuses
    assert_equal @material_b_1, second[0].record
  end

  test 'single-item lookup uses the same app routing and fetch status contract' do
    assert_equal @material_a_1, GlobalID::Locator.locate(catalog_gid('catalog_a', '1'))
    assert_equal @material_b_1, GlobalID::Locator.locate(catalog_gid('catalog_b', '1'))
    assert_nil GlobalID::Locator.locate(catalog_gid('catalog_a', 'missing'))
    assert_equal @material_b_999, GlobalID::Locator.fetch(catalog_gid('catalog_b', '999'))

    assert_raises(GlobalID::Locator::RecordNotFound) do
      GlobalID::Locator.fetch(catalog_gid('catalog_a', '999'))
    end

    @locator_b.unavailable = true
    assert_raises(CatalogDirectoryLocator::CatalogUnavailable) do
      GlobalID::Locator.locate(catalog_gid('catalog_b', '1'))
    end
    assert_raises(GlobalID::Locator::RecordUnavailable) do
      GlobalID::Locator.fetch(catalog_gid('catalog_b', '1'))
    end
  end

  test 'only restriction marks excluded positions as disallowed' do
    gids = [catalog_gid('catalog_a', '1'), catalog_gid('catalog_b', '1')]

    report = GlobalID::Locator.locate_many_with_status(gids, only: String)

    assert_equal %i[disallowed disallowed], report.statuses
    assert_equal [], @locator_a.batch_calls
    assert_equal [], @locator_b.batch_calls
  end

  test 'legacy locate_many routes mixed apps through separate locators in input order' do
    gids = [
      catalog_gid('catalog_a', '1'),
      catalog_gid('catalog_b', '1'),
      catalog_gid('catalog_a', '2'),
      catalog_gid('catalog_b', '2'),
      catalog_gid('catalog_a', '1')
    ]

    found = GlobalID::Locator.locate_many(gids)

    assert_equal [@material_a_1, @material_b_1, @material_a_2, @material_b_2, @material_a_1],
                 found
    assert_equal [['1', '2', '1']], @locator_a.batch_calls
    assert_equal [['1', '2']], @locator_b.batch_calls
  end

  test 'large mixed batches make round trips proportional to app and model groups' do
    counting_a = CountingCatalogLocator.new(
      CatalogMaterial => material_records(1_000, 'a'),
      CatalogDocument => document_records(1_000, 'a')
    )
    counting_b = CountingCatalogLocator.new(
      CatalogMaterial => material_records(1_000, 'b'),
      CatalogDocument => document_records(1_000, 'b')
    )
    GlobalID::Locator.use :catalog_a, counting_a
    GlobalID::Locator.use :catalog_b, counting_b

    gids = []
    1_000.times do |index|
      id = index.to_s
      gids << catalog_gid('catalog_a', id, 'CatalogMaterial')
      gids << catalog_gid('catalog_a', "doc-#{id}", 'CatalogDocument')
      gids << catalog_gid('catalog_b', id, 'CatalogMaterial')
      gids << catalog_gid('catalog_b', "doc-#{id}", 'CatalogDocument')
    end

    report = GlobalID::Locator.locate_many_with_status(gids)

    assert_equal 4_000, report.found_entries.size
    assert_equal 4_000, report.records.size
    assert_equal 2, counting_a.round_trips
    assert_equal 2, counting_b.round_trips
    assert_equal ['CatalogMaterial', 'CatalogDocument'], counting_a.query_groups.map(&:first)
    assert_equal ['CatalogMaterial', 'CatalogDocument'], counting_b.query_groups.map(&:first)
    assert_equal 1_000, counting_a.query_groups.find { |model, _| model == 'CatalogMaterial' }.last.size
    assert_equal 1_000, counting_a.query_groups.find { |model, _| model == 'CatalogDocument' }.last.size
  end

  test 'single-app locate_many keeps the direct one-locator fast path' do
    counting = CountingCatalogLocator.new(CatalogMaterial => material_records(2_000, 'single'))
    GlobalID::Locator.use :single_catalog, counting

    gids = 2_000.times.map { |index| catalog_gid('single_catalog', index.to_s) }
    found = GlobalID::Locator.locate_many(gids)

    assert_equal 2_000, found.size
    assert_equal 1, counting.round_trips
  end

  private
    def catalog_gid(app, id, model = 'CatalogMaterial')
      "gid://#{app}/#{model}/#{id}"
    end

    def material_records(count, source)
      count.times.each_with_object({}) do |index, records|
        records[index.to_s] = CatalogMaterial.new(index.to_s, source)
      end
    end

    def document_records(count, source)
      count.times.each_with_object({}) do |index, records|
        id = "doc-#{index}"
        records[id] = CatalogDocument.new(id, source)
      end
    end
end
