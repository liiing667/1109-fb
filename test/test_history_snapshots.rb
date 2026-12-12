# frozen_string_literal: true

require 'test_helper'

describe 'PublicActivity History Snapshot Rendering' do
  include PublicActivity::ViewHelpers

  def view_root
    File.expand_path('views', __dir__)
  end

  def count_sql_queries
    queries = []
    subscription = ActiveSupport::Notifications.subscribe('sql.active_record') do |_name, _started, _finished, _id, payload|
      sql = payload[:sql].to_s
      next if sql.match?(/\A(?:BEGIN|COMMIT|ROLLBACK|PRAGMA|SAVEPOINT|RELEASE)/i)

      queries << sql
    end

    yield
    queries
  ensure
    ActiveSupport::Notifications.unsubscribe(subscription)
  end

  def create_material_with_activity(name:, snapshot:)
    material = @material_class.create!(name: name)
    activity = material.create_activity(
      :approved,
      key: 'material.approved',
      params: { material_name: snapshot }
    )
    [material, activity]
  end

  before do
    skip 'These history snapshot/batch tests use the ActiveRecord test schema' unless
      PublicActivity.config.orm == :active_record

    @controller.class.prepend_view_path(view_root)
    @material_class = article
    @old_name = 'Approved Certificate Material'
    @new_name = 'Renamed Current Material'

    @material = @material_class.create!(name: @old_name)
    @approval = @material.create_activity(
      :approved,
      key: 'material.approved',
      params: { material_name: @old_name }
    )
    @material.update!(name: @new_name)
    @approval.reload
  end

  after do
    PublicActivity.set_controller(nil)

    if @material_class
      material_ids = @material_class.ids
      PublicActivity::Activity.where(
        trackable_type: 'Article',
        trackable_id: material_ids
      ).delete_all
      @material_class.delete_all
    end
  end

  it 'keeps the approved name in the persisted snapshot after the source is renamed' do
    stored_parameters = @approval.parameters.with_indifferent_access

    assert_equal @old_name, stored_parameters[:material_name]
    assert_equal @new_name, @material.reload.name
    assert_equal @old_name, @approval.historical_name([:material_name])
    assert_equal @old_name, @approval.snapshot_name
    refute_equal @new_name, @approval.historical_name([:material_name])
  end

  it 'uses the same historical snapshot through direct rendering and the view helper' do
    @approval.render(self, display: 'material/public_history')
    assert_includes rendered, "PUBLIC_HISTORY:#{@old_name}"

    render_activity(@approval, display: 'material/admin_history')
    assert_includes rendered, "ADMIN_HISTORY:#{@old_name}"
  end

  it 'keeps render-time page parameters out of the stored activity history' do
    stored_parameters = @approval.parameters.dup

    @approval.render(
      self,
      display: 'material/public_history',
      material_name: 'Page Override Name',
      view_mode: 'public-page'
    )

    assert_equal stored_parameters, @approval.parameters
    assert_nil @approval.parameters.with_indifferent_access[:display]
    assert_nil @approval.parameters.with_indifferent_access[:view_mode]
    assert_includes rendered, @old_name
    refute_includes rendered, 'Page Override Name'
  end

  it 'does not reuse a previous render projection when options change' do
    @approval.render(self, display: 'option_probe', view_mode: 'first-view')
    assert_includes rendered, 'OPTION_PROBE_VIEW_MODE=first-view'

    @approval.render(self, display: 'option_probe', view_mode: 'second-view')
    assert_includes rendered, 'OPTION_PROBE_VIEW_MODE=second-view'
  end

  it 'can explicitly build template parameters only from the persisted snapshot' do
    @approval.render(
      self,
      display: 'option_probe',
      view_mode: 'page-option',
      clear_display_params: true
    )

    assert_includes rendered, 'OPTION_PROBE_VIEW_MODE='
    assert_includes rendered, "SNAPSHOT=#{@old_name}"
  end

  it 'does not mutate the caller-provided render options hash' do
    options = { display: 'option_probe', view_mode: 'caller-option' }

    @approval.render(self, options)

    assert_equal(
      { display: 'option_probe', view_mode: 'caller-option' },
      options
    )
  end

  it 'renders a mixed batch from each record snapshot without carrying options between renders' do
    cards = 3.times.map do |index|
      _material, activity = create_material_with_activity(
        name: "Batch Source #{index}",
        snapshot: "Batch Snapshot #{index}"
      )
      activity
    end

    html = render_activities(
      cards,
      display: 'batch_history_card',
      view_mode: 'batch-view'
    )
    cards.each_with_index do |activity, index|
      assert_includes html,
                      "BATCH_CARD:#{activity.id}:Batch Snapshot #{index}:batch-view"
    end

    second_html = render_activities(
      cards,
      display: 'batch_history_card',
      view_mode: 'second-batch'
    )
    cards.each_with_index do |activity, index|
      assert_includes second_html,
                      "BATCH_CARD:#{activity.id}:Batch Snapshot #{index}:second-batch"
    end
    refute_includes second_html, 'batch-view'
  end

  it 'groups trackable source queries once per type for a batch and reuses the cache' do
    cards = 20.times.map do |index|
      _material, activity = create_material_with_activity(
        name: "Query Source #{index}",
        snapshot: "Query Snapshot #{index}"
      )
      activity
    end

    queries = count_sql_queries do
      PublicActivity::TrackablePreloader.preload(cards)
    end
    article_queries = queries.select { |sql| sql =~ /FROM "articles"/i }

    assert_equal 1, article_queries.size
    assert_includes article_queries.first.upcase, 'IN'

    follow_up_queries = count_sql_queries do
      cards.each { |activity| activity.historical_name([:material_name]) }
    end
    assert_empty follow_up_queries.select { |sql| sql =~ /FROM "articles"/i }
  end

  it 'falls back to a preloaded current source for legacy records without a snapshot' do
    material = @material_class.create!(name: 'Current Legacy Source Name')
    legacy = PublicActivity::Activity.create!(
      key: 'material.approved',
      trackable: material,
      parameters: {}
    )

    PublicActivity::TrackablePreloader.preload([legacy])

    queries = count_sql_queries do
      assert_equal 'Current Legacy Source Name', legacy.historical_name([:material_name])
    end
    assert_empty queries.select { |sql| sql =~ /FROM "articles"/i }
  end

  it 'reports missing sources with snapshot or explicit fallback results' do
    lost_snapshot = PublicActivity::Activity.new(
      key: 'material.approved',
      trackable_type: 'Article',
      trackable_id: 999_999_999,
      parameters: { material_name: 'Lost Approved Name' }
    )
    lost_snapshot.save!(validate: false)

    lost_legacy = PublicActivity::Activity.new(
      key: 'material.approved',
      trackable_type: 'Article',
      trackable_id: 999_999_998,
      parameters: {}
    )
    lost_legacy.save!(validate: false)

    PublicActivity::TrackablePreloader.preload([lost_snapshot, lost_legacy])

    assert_equal 'Lost Approved Name', lost_snapshot.historical_name([:material_name])
    assert_nil lost_legacy.historical_name([:material_name])
    assert_equal(
      'Deleted Material',
      lost_legacy.historical_name([:material_name], fallback: 'Deleted Material')
    )
    assert lost_legacy.trackable_missing?
  end

  it 'loads only the paginated activity page source ids during batch preloading' do
    25.times do |index|
      create_material_with_activity(name: "Page Source #{index}", snapshot: "Page Snapshot #{index}")
    end

    page = PublicActivity::Activity.where(key: 'material.approved').order(:id).limit(10)
    activities = page.to_a

    queries = count_sql_queries do
      PublicActivity::TrackablePreloader.preload(page)
    end
    article_queries = queries.select { |sql| sql =~ /FROM "articles"/i }

    assert_equal 10, activities.size
    assert_equal 1, article_queries.size
    assert_includes article_queries.first.upcase, 'IN'
  end

  it 'supports declarative snapshot mapping in tracked options' do
    snapshot_class = article(snapshots: { archived_material_name: :name })
    material = snapshot_class.create!(name: 'Declared Snapshot Name')
    activity = material.activities.where(key: 'article.create').last

    assert_equal(
      'Declared Snapshot Name',
      activity.parameters.with_indifferent_access[:archived_material_name]
    )
  ensure
    if snapshot_class
      ids = snapshot_class.ids
      PublicActivity::Activity.where(
        trackable_type: 'Article',
        trackable_id: ids
      ).delete_all
      snapshot_class.delete_all
    end
  end
end
