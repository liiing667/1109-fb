require 'spec_helper'

module RelationPageApprovalSpec
  class Material < ActiveRecord::Base
    self.table_name = 'approval_materials'

    has_many :reviews, class_name: 'Review', foreign_key: :material_id
  end

  class Review < ActiveRecord::Base
    self.table_name = 'approval_reviews'

    belongs_to :material, class_name: 'Material', foreign_key: :material_id
  end

  # The professional approval model is an ActiveType extension of the already
  # filtered material model. It adds presentation/workflow attributes without
  # changing the persisted table or losing the original relation conditions.
  class ProfessionalMaterial < ActiveType::Record[Material]
    attribute :professional_decision, :string
  end

  # A small request-side desk. The source relation carries the business range
  # selected on the approval screen; the professional model adds the alias-aware
  # review conditions. Pagination and writes always start from that intersection.
  class ApprovalDesk
    attr_reader :scope, :material_status, :page_number, :per_page_size

    def initialize(scope:, material_status:, page: 1, per_page: 3)
      @scope = scope
      @material_status = material_status
      @page_number = page
      @per_page_size = per_page
    end

    def source_relation
      Material.where(business_scope: scope, status: material_status)
    end

    def professional_relation
      casted = ActiveType.cast(source_relation, ProfessionalMaterial)

      casted
        .joins(<<~SQL)
          INNER JOIN approval_reviews AS primary_reviews
            ON primary_reviews.material_id = approval_materials.id
        SQL
        .joins(<<~SQL)
          INNER JOIN approval_reviews AS specialist_reviews
            ON specialist_reviews.material_id = approval_materials.id
        SQL
        .where(
          'primary_reviews.role = ? AND primary_reviews.status = ? AND ' \
          'specialist_reviews.role = ? AND specialist_reviews.status = ?',
          'primary', 'approved', 'specialist', 'approved'
        )
    end

    def ordered_relation
      professional_relation.order(
        'approval_materials.sort_rank ASC, approval_materials.id ASC'
      )
    end

    def page
      ActiveType::RelationPage.call(
        ordered_relation,
        page: page_number,
        per_page: per_page_size
      )
    end

    def approve_page!
      current_page = page
      ProfessionalMaterial.where(id: current_page.ids)
        .update_all(status: 'professional_approved')
      current_page
    end

    def approve_all_matching!
      matching_ids = ordered_relation.group('approval_materials.id').to_a.map(&:id)
      ProfessionalMaterial.where(id: matching_ids)
        .update_all(status: 'professional_approved')
      matching_ids
    end
  end
end

describe 'ActiveType::RelationPage with an approval queue' do
  def create_material(id, scope: 'education', status: 'selected', sort_rank: id)
    RelationPageApprovalSpec::Material.create!(
      id: id,
      business_scope: scope,
      status: status,
      sort_rank: sort_rank
    )
  end

  def create_review(material_id, role, status: 'approved')
    RelationPageApprovalSpec::Review.create!(
      material_id: material_id,
      role: role,
      status: status
    )
  end

  def desk(page: 1, per_page: 3, scope: 'education', material_status: 'selected')
    RelationPageApprovalSpec::ApprovalDesk.new(
      scope: scope,
      material_status: material_status,
      page: page,
      per_page: per_page
    )
  end

  before do
    # Seven materials satisfy both the original business filter and both
    # professional review aliases. Material 1 has three primary review rows
    # and material 2 has two, so the joined result contains duplicate base rows.
    (1..7).each { |id| create_material(id) }

    (1..7).each do |id|
      primary_review_count =
        case id
        when 1 then 3
        when 2 then 2
        else 1
        end

      primary_review_count.times { create_review(id, 'primary') }
      create_review(id, 'specialist')
    end

    # Correct business scope/status but a professional review is not approved.
    create_material(8)
    create_review(8, 'primary', status: 'rejected')
    create_review(8, 'specialist', status: 'pending')

    # Professionally eligible but outside the originally selected business scope.
    create_material(9, scope: 'health', sort_rank: 9)
    create_review(9, 'primary')
    create_review(9, 'specialist')

    # Professionally eligible but outside the originally selected material status.
    create_material(10, status: 'archived', sort_rank: 10)
    create_review(10, 'primary')
    create_review(10, 'specialist')

    # In the business set, but missing the specialist alias condition.
    create_material(11, sort_rank: 11)
    create_review(11, 'primary')
  end

  it 'casts the filtered relation to the professional model' do
    result = desk.page

    expect(result.records).to all(
      be_a(RelationPageApprovalSpec::ProfessionalMaterial)
    )
    expect(result.ids).to eq([1, 2, 3])
  end

  it 'keeps the original business filter and both aliased professional conditions' do
    sql = desk.ordered_relation.to_sql
    normalized_sql = sql.gsub(/["`]/, '')

    expect(normalized_sql).to include('approval_materials.business_scope =')
    expect(normalized_sql).to include('approval_materials.status =')
    expect(normalized_sql).to include('primary_reviews.material_id =')
    expect(normalized_sql).to include('primary_reviews.status =')
    expect(normalized_sql).to include('specialist_reviews.material_id =')
    expect(normalized_sql).to include('specialist_reviews.status =')

    result = desk.page
    expect(result.ids).to eq([1, 2, 3])
  end

  it 'returns stable unique pages when joins multiply association rows' do
    pages = (1..3).map { |page_number| desk(page: page_number).page }

    expect(pages.map(&:ids)).to eq([[1, 2, 3], [4, 5, 6], [7]])
    expect(pages.flat_map(&:ids)).to eq((1..7).to_a)
    expect(pages.flat_map { |page| page.records.map(&:id) }).to eq((1..7).to_a)
    expect(pages.first.total_count).to eq(7)
    expect(pages.first.total_pages).to eq(3)
  end

  it 'reproduces the duplicate-row displacement of a plain joined limit page' do
    plain_page_ids = desk.ordered_relation.limit(3).to_a.map(&:id)

    # Material 1 has three matching primary review rows, so a plain LIMIT 3
    # returns three copies of material 1 and never reaches material 2 or 3.
    expect(plain_page_ids).to eq([1, 1, 1])
  end

  it 'returns an empty page and zero totals for an empty intersection' do
    result = desk(scope: 'missing-business-scope').page

    expect(result.ids).to eq([])
    expect(result.records).to eq([])
    expect(result.empty?).to be(true)
    expect(result.total_count).to eq(0)
    expect(result.total_pages).to eq(0)

    beyond_last = desk(page: 4).page
    expect(beyond_last.ids).to eq([])
    expect(beyond_last.records).to eq([])
  end

  it 'limits a page write to the visible valid set' do
    result = desk(page: 1).approve_page!

    expect(result.ids).to eq([1, 2, 3])
    material = RelationPageApprovalSpec::Material
    expect(material.where(status: 'professional_approved').pluck(:id).sort).to eq([1, 2, 3])
    expect(material.where.not(id: [1, 2, 3]).where(status: 'professional_approved').count).to eq(0)
  end

  it 'limits a bulk write to every record satisfying the composed filters' do
    matching_ids = desk.approve_all_matching!

    expect(matching_ids.sort).to eq((1..7).to_a)
    material = RelationPageApprovalSpec::Material
    expect(material.where(status: 'professional_approved').pluck(:id).sort).to eq((1..7).to_a)
    expect(material.where(id: [8, 9, 10, 11]).where(status: 'professional_approved').count).to eq(0)
  end

  it 'asks the database for only one bounded page of distinct keys at scale' do
    bulk_materials = (1000...1500).map do |id|
      { id: id, business_scope: 'bulk', status: 'selected', sort_rank: id }
    end
    RelationPageApprovalSpec::Material.insert_all!(bulk_materials)

    bulk_reviews = []
    (1000...1500).each do |material_id|
      3.times { bulk_reviews << { material_id: material_id, role: 'primary', status: 'approved' } }
      bulk_reviews << { material_id: material_id, role: 'specialist', status: 'approved' }
    end
    RelationPageApprovalSpec::Review.insert_all!(bulk_reviews)

    queries = []
    subscription = ActiveSupport::Notifications.subscribe('sql.active_record') do |*args|
      queries << args.last[:sql]
    end

    begin
      result = desk(scope: 'bulk', per_page: 20).page
    ensure
      ActiveSupport::Notifications.unsubscribe(subscription)
    end

    expect(result.ids.size).to eq(20)
    expect(result.ids.uniq.size).to eq(20)
    expect(result.records.size).to eq(20)

    key_page_query = queries.find do |sql|
      sql.include?('GROUP BY') && sql.include?('LIMIT')
    end
    expect(key_page_query).not_to be_nil
    expect(key_page_query).to match(/LIMIT/)
  end
end
