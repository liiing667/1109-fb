# frozen_string_literal: true
require 'helper'

# A checklist mixes GlobalIDs of different business models (body documents,
# supplement documents, ...), only some of which have the associations to eager
# load. These tests pin down the access pattern the locator must produce when
# serving such a mixed list.
class AuditChecklistLocatorTest < ActiveSupport::TestCase
  setup do
    [BodyDocument, SupplementDocument, ArchivedDocument].each(&:reset_query_log!)
  end

  test 'per-model includes are only applied to the matching class' do
    gids = [
      BodyDocument.new('1').to_gid,
      SupplementDocument.new('2').to_gid,
      BodyDocument.new('3').to_gid
    ]

    found = GlobalID::Locator.locate_many(gids, includes: { BodyDocument => :attachments })

    assert_equal [BodyDocument.new('1'), SupplementDocument.new('2'), BodyDocument.new('3')], found
    assert_equal [:attachments], BodyDocument.includes_log
    assert_equal [], SupplementDocument.includes_log
  end

  test 'per-model includes are inherited by subclasses' do
    gids = [
      BodyDocument::Revision.new('1').to_gid,
      SupplementDocument.new('2').to_gid
    ]

    GlobalID::Locator.locate_many(gids, includes: { BodyDocument => :attachments })

    assert_equal [:attachments], BodyDocument.includes_log
    assert_equal [], SupplementDocument.includes_log
  end

  test 'per-model includes can be keyed by a module' do
    gids = [
      ArchivedDocument.new('1').to_gid,
      BodyDocument.new('2').to_gid
    ]

    GlobalID::Locator.locate_many(gids, includes: { Archivable => :archive })

    assert_equal [:archive], ArchivedDocument.includes_log
    assert_equal [], BodyDocument.includes_log
  end

  test 'a per-model includes hash leaves unmatched classes untouched' do
    gid = SupplementDocument.new('2').to_gid

    found = GlobalID::Locator.locate(gid, includes: { BodyDocument => :attachments })

    assert_equal SupplementDocument.new('2'), found
    assert_equal [], SupplementDocument.includes_log
  end

  test 'a plain includes value is still applied to every class' do
    gids = [
      BodyDocument.new('1').to_gid,
      BodyDocument::Revision.new('2').to_gid
    ]

    GlobalID::Locator.locate_many(gids, includes: :attachments)

    assert_equal [:attachments], BodyDocument.includes_log
  end

  test 'a nested Active Record style includes hash is passed through unchanged' do
    gid = BodyDocument.new('1').to_gid

    GlobalID::Locator.locate(gid, includes: { attachments: :blob })

    assert_equal [{ attachments: :blob }], BodyDocument.includes_log
  end

  test 'missing records keep their original position when ignoring missing' do
    gids = [
      BodyDocument.new('1').to_gid,
      BodyDocument.new('gone').to_gid,
      SupplementDocument.new('2').to_gid,
      BodyDocument.new('gone').to_gid
    ]

    found = GlobalID::Locator.locate_many(gids, ignore_missing: true)

    assert_equal [BodyDocument.new('1'), nil, SupplementDocument.new('2'), nil], found
  end

  test 'repeated GIDs are queried only once but repeated in the result' do
    gids = [
      BodyDocument.new('1').to_gid,
      BodyDocument.new('1').to_gid,
      BodyDocument.new('2').to_gid
    ]

    found = GlobalID::Locator.locate_many(gids, ignore_missing: true)

    assert_equal [BodyDocument.new('1'), BodyDocument.new('1'), BodyDocument.new('2')], found
    assert found.first.equal?(found.second), 'the repeated GID should resolve to the same loaded record'
    assert_equal [[:where, %w[1 2]]], BodyDocument.query_log
  end

  test 'repeated GIDs are deduplicated on the find path as well' do
    gids = [BodyDocument.new('1').to_gid, BodyDocument.new('1').to_gid]

    found = GlobalID::Locator.locate_many(gids)

    assert_equal [BodyDocument.new('1'), BodyDocument.new('1')], found
    assert_equal [[:find, %w[1]]], BodyDocument.query_log
  end

  test 'SQL round trips are split into batches per model class' do
    body_gids = 6.times.map { |index| BodyDocument.new(index.to_s).to_gid }
    supplement_gids = 3.times.map { |index| SupplementDocument.new(index.to_s).to_gid }

    GlobalID::Locator.locate_many(body_gids + supplement_gids, batch_size: 2, ignore_missing: true)

    # 6 body ids in batches of 2 -> 3 trips; 3 supplement ids -> 2 trips.
    assert_equal 3, BodyDocument.query_log.size
    assert_equal 2, SupplementDocument.query_log.size
    body_batches = BodyDocument.query_log.map { |_kind, ids| ids }
    assert_equal [%w[0 1], %w[2 3], %w[4 5]], body_batches
    assert_equal [%w[0 1], %w[2]], SupplementDocument.query_log.map { |_kind, ids| ids }
  end

  test 'round trips stay proportional to batches instead of checklist size' do
    gids = 100.times.map { |index| BodyDocument.new(index.to_s).to_gid }

    GlobalID::Locator.locate_many(gids, batch_size: 50, ignore_missing: true)

    assert_equal 2, BodyDocument.query_log.size
  end

  test 'batching works through find when missing records are not ignored' do
    gids = 5.times.map { |index| BodyDocument.new(index.to_s).to_gid }

    found = GlobalID::Locator.locate_many(gids, batch_size: 2)

    assert_equal 5.times.map { |index| BodyDocument.new(index.to_s) }, found
    assert_equal [[:find, %w[0 1]], [:find, %w[2 3]], [:find, %w[4]]], BodyDocument.query_log
  end

  test 'batching, dedup, per-model includes and nil placeholders compose' do
    gids = [
      BodyDocument.new('1').to_gid,
      BodyDocument.new('gone').to_gid,
      BodyDocument.new('1').to_gid,
      SupplementDocument.new('2').to_gid,
      SupplementDocument.new('2').to_gid
    ]

    found = GlobalID::Locator.locate_many(
      gids,
      includes: { BodyDocument => :attachments },
      ignore_missing: true,
      batch_size: 2
    )

    assert_equal [BodyDocument.new('1'), nil, BodyDocument.new('1'), SupplementDocument.new('2'), SupplementDocument.new('2')], found
    assert_equal [:attachments], BodyDocument.includes_log
    assert_equal [], SupplementDocument.includes_log
    assert_equal [[:where, %w[1]]], BodyDocument.query_log
    assert_equal [[:where, %w[2]]], SupplementDocument.query_log
  end
end
