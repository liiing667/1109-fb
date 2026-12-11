# frozen_string_literal: true

require 'test_helper'

describe 'PublicActivity temporary (request-scoped) options' do
  before do
    # Every test starts with no leftover temporary state.
    PublicActivity::RequestStore.clear
    @article = article.new
    @article.save
  end

  after do
    PublicActivity::RequestStore.clear
    PublicActivity.set_controller(nil)
  end

  describe 'first failure followed by a retry on the same instance' do
    it 'keeps the temporary note across a failed validation and applies it on retry' do
      skip 'validation failure contract is specific to ActiveRecord' unless active_record_orm?
      failed_record = PublicActivity::Activity.new.tap { |a| a.errors.add(:base, 'not unique') }
      PublicActivity::Adapter
        .expects(:create_activity)
        .twice
        .with do |trackable, options|
          trackable == @article &&
            options[:key] == 'article.broadcast' &&
            options[:parameters] == { note: 'tonight only' }
        end
        .returns(
          failed_record, # first attempt: uniqueness rejection, not persisted
          PublicActivity::Activity.create!(
            key: 'article.broadcast',
            trackable: @article,
            parameters: { note: 'tonight only' }
          )
        )

      PublicActivity.with_request do
        @article.activity key: 'article.broadcast', params: { note: 'tonight only' }

        failed = @article.create_activity
        refute failed.persisted?, 'the uniqueness rejection must not persist an activity'
        assert_equal({ note: 'tonight only' }, @article.activity_params,
                     'a failed attempt must not consume the temporary note')

        retried = @article.create_activity
        assert retried.persisted?
        assert_equal({ note: 'tonight only' }, retried.parameters)
      end

      # After success the temporary note is consumed.
      assert_equal({}, @article.activity_params)
    end

    it 'does not reset options when the non-bang adapter reports failure' do
      skip 'validation failure contract is specific to ActiveRecord' unless active_record_orm?
      PublicActivity::Adapter.stubs(:create_activity).returns(
        PublicActivity::Activity.new.tap { |a| a.errors.add(:base, 'boom') }
      )

      PublicActivity.with_request do
        @article.activity key: 'article.broadcast', owner: User.create!(name: 'anchor')
        result = @article.create_activity

        refute result.persisted?
        refute_nil @article.activity_owner
        refute_nil @article.activity_key
      end
    end

    it 'keeps temporary options after create_activity! raises, then succeeds on retry' do
      skip 'validation failure contract is specific to ActiveRecord' unless active_record_orm?
      PublicActivity::Adapter
        .expects(:create_activity!)
        .twice
        .raises(ActiveRecord::RecordInvalid, 'uniqueness rejected')
        .then.raises(StandardError, 'still broken')

      PublicActivity.with_request do
        @article.activity key: 'article.broadcast', params: { note: 'retry me' }

        assert_raises(ActiveRecord::RecordInvalid) { @article.create_activity! }
        assert_equal({ note: 'retry me' }, @article.activity_params,
                     'a raising attempt must not consume the temporary note')

        assert_raises(StandardError) { @article.create_activity! }
        assert_equal({ note: 'retry me' }, @article.activity_params)
      end
    end

    it 'rolls back temporary state when the request itself raises' do
      assert_raises(RuntimeError) do
        PublicActivity.with_request do
          @article.activity params: { note: 'dying request' }
          raise 'downstream notification exploded'
        end
      end

      refute PublicActivity::RequestStore.key?(@article),
             'a failed request must take its temporary state down with it'
      assert_equal({}, @article.activity_params)
    end
  end

  describe 'two parallel requests of the same kind' do
    it 'isolates a temporary note from a parallel request sending an empty note' do
      shared = article.new
      shared.save

      begin
        # Request A opens first and carries the note that failed validation.
        PublicActivity.begin_request
        shared.activity key: 'article.broadcast', params: { note: 'first note' }

        # Request B runs concurrently against the same object with an empty note.
        PublicActivity.begin_request
        shared.activity key: 'article.broadcast', params: {}

        assert_equal({}, shared.activity_params,
                     'the empty-note request must not see the other request note')

        activity_b = shared.create_activity
        assert activity_b.persisted?
        assert_equal({}, activity_b.parameters)
        PublicActivity.end_request # B finishes cleanly.

        # Back in request A: its own note is still there for its retry.
        assert_equal({ note: 'first note' }, shared.activity_params)
        activity_a = shared.create_activity
        assert activity_a.persisted?
        assert_equal({ note: 'first note' }, activity_a.parameters)

        PublicActivity.end_request # A finishes.

        refute PublicActivity::RequestStore.key?(shared),
               'no temporary state survives the active requests'
      ensure
        PublicActivity::RequestStore.clear
      end
    end

    it 'reference counts nested requests and only clears at the outermost end' do
      begin
        PublicActivity.begin_request
        @article.activity params: { note: 'outer' }

        PublicActivity.begin_request
        assert_equal 2, PublicActivity::RequestStore.active_requests
        PublicActivity.end_request
        assert_equal 1, PublicActivity::RequestStore.active_requests
        assert PublicActivity::RequestStore.key?(@article),
               'inner request ending must not discard outer request state'

        PublicActivity.end_request
        assert_equal 0, PublicActivity::RequestStore.active_requests
        refute PublicActivity::RequestStore.key?(@article)
      ensure
        PublicActivity::RequestStore.clear
      end
    end
  end

  describe 'downstream reconciliation against the real activity table' do
    it 'persists the temporary note exactly once on the successful activity' do
      PublicActivity.with_request do
        @article.activity key: 'article.handoff', params: { note: 'shift note' }
        @article.create_activity
      end

      stored = PublicActivity::Activity.where(
        trackable: @article, key: 'article.handoff'
      ).to_a
      assert_equal 1, stored.size
      assert_equal({ note: 'shift note' }, stored.first.parameters)
    end

    it 'treats a legitimate empty note as empty, never borrowing another note' do
      PublicActivity.with_request do
        @article.activity key: 'article.handoff', params: {}
        @article.create_activity
      end

      stored = PublicActivity::Activity.where(
        trackable: @article, key: 'article.handoff'
      ).to_a
      assert_equal 1, stored.size
      assert_equal({}, stored.first.parameters)
    end
  end

  describe 'plain updates without temporary notes' do
    it 'does not build or read per-instance request state for 100k updates' do
      klass = article
      many = klass.new
      many.save

      # No request is active, so the registry must never be built or read.
      refute PublicActivity::RequestStore.allocated?

      100_000.times do
        many.name = SecureRandom.hex(4)
        many.save
      end

      refute PublicActivity::RequestStore.allocated?,
             'plain updates must never allocate per-instance temporary state'
      # And the massive count only creates one activity per real update.
      assert_equal 100_001, many.activities.count
    end

    it 'leaves legacy plain activities untouched and reuses original options outside requests' do
      legacy = article.new
      legacy.activity key: 'legacy.key', params: { source: 'ivar' }
      legacy.save

      assert_equal 'legacy.key', legacy.activities.last.key
      assert_equal({ source: 'ivar' }, legacy.activities.last.parameters)
      # Successful creation still resets the instance options (legacy contract).
      assert_equal({}, legacy.activity_params)
      assert_nil legacy.activity_key
    end
  end

  def active_record_orm?
    PublicActivity.config.orm == :active_record
  end
end
