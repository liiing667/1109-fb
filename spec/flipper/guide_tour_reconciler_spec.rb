require 'set'
require 'flipper/guide_tour'

RSpec.describe Flipper::GuideTour::Reconciler do
  let(:memory_adapter) { Flipper::Adapters::Memory.new }
  let(:operation_logger) { Flipper::Adapters::OperationLogger.new(memory_adapter) }
  let(:flipper) { Flipper.new(operation_logger) }
  let(:registration_book) { Flipper::GuideTour::RegistrationBook.new }
  let(:reconciler) { described_class.new(flipper, registration_book) }

  let(:visitor_a) { 'visitor-42' }
  let(:visitor_b) { 'visitor-88' }
  let(:visitor_c) { 'visitor-77' }
  let(:matinee) { 'tour-matinee' }
  let(:evening) { 'tour-evening' }
  let(:workshop) { 'tour-workshop' }
  let(:first_seen) { Time.utc(2026, 12, 12, 8, 0, 0) }

  before do
    # Visitor A starts the pilot with an on-site short card.
    first_registration = registration_book.register(
      submission_id: 'registration-a-card-1',
      visitor_id: visitor_a,
      name: 'Lin Xia',
      identifier: 'card-7',
      kind: :onsite_card,
      submitted_at: first_seen
    )
    expect(first_registration).not_to be_duplicate

    # The same submit is retried (double click / network retry).
    duplicate_registration = registration_book.register(
      submission_id: 'registration-a-card-1',
      visitor_id: visitor_a,
      name: 'Lin Xia',
      identifier: 'card-7',
      kind: :onsite_card,
      submitted_at: first_seen
    )
    expect(duplicate_registration).to be_duplicate
    expect(registration_book.registrations.size).to eq(1)

    # Consent is an idempotent actor-set write keyed by the presented card.
    reconciler.record_consent(matinee, identifier: 'card-7')
    reconciler.record_consent(matinee, identifier: 'card-7')
    expect(flipper.feature(matinee).actors_value).to eq(Set['card-7'])

    # A later formal registration is a different identifier. Without identity
    # history, the ordinary new-number read cannot see the old card consent.
    registration_book.register(
      submission_id: 'registration-a-formal',
      visitor_id: visitor_a,
      identifier: visitor_a,
      kind: :formal_number,
      submitted_at: first_seen + 3_600
    )
    expect(flipper.enabled?(matinee, Flipper::Actor.new(visitor_a))).to be(false)

    # The formal number also submits consent twice; the gate set stays unique.
    reconciler.record_consent(matinee, identifier: visitor_a)
    reconciler.record_consent(matinee, identifier: visitor_a)
    expect(flipper.feature(matinee).actors_value).to eq(Set['card-7', visitor_a])

    # A loses/damages the card and receives replacement card-9.
    registration_book.replace_card(
      visitor_id: visitor_a,
      old_value: 'card-7',
      new_value: 'card-9',
      issued_at: first_seen + 7_200
    )

    # The recycled short number card-7 is later issued to visitor B.
    registration_book.reissue_identifier(
      value: 'card-7',
      from_visitor_id: visitor_a,
      to_visitor_id: visitor_b,
      issued_at: first_seen + 10_800
    )
    registration_book.register(
      submission_id: 'registration-b-reused-card',
      visitor_id: visitor_b,
      name: 'Chen Mo',
      identifier: 'card-7',
      kind: :reissued_card,
      submitted_at: first_seen + 10_800
    )
    registration_book.register(
      submission_id: 'registration-b-formal',
      visitor_id: visitor_b,
      identifier: visitor_b,
      kind: :formal_number,
      submitted_at: first_seen + 11_000
    )
    registration_book.register(
      submission_id: 'registration-c-formal',
      visitor_id: visitor_c,
      name: 'Wei An',
      identifier: visitor_c,
      kind: :formal_number,
      submitted_at: first_seen + 12_000
    )

    # Consent records in the other relevant sessions.
    reconciler.record_consent(evening, identifier: 'card-9')
    reconciler.record_consent(workshop, identifier: visitor_b)
    reconciler.record_consent(workshop, identifier: visitor_c)

    # Many unrelated activities exist; reconciliation must not scan all of them.
    100.times do |index|
      flipper.enable_actor("unrelated-activity-#{index}", Flipper::Actor.new("User;#{index}"))
    end
    operation_logger.reset
  end

  it 'explains historical and current identities and identifies affected sessions' do
    report = reconciler.reconcile(
      visitor_ids: [visitor_a],
      session_ids: [matinee, evening]
    )

    expect(report.affected_session_ids).to eq([matinee, evening])

    matinee_report = report.session_report(matinee)
    expect(matinee_report.matches_by_visitor[visitor_a]).to match_array(['card-7', visitor_a])
    expect(report.session_report(evening).matches_by_visitor[visitor_a]).to eq(['card-9'])

    incident = report.incidents.find do |record|
      record.session_id == matinee && record.identifier == 'card-7'
    end
    expect(incident).not_to be_nil
    expect(incident.historical_subject_id).to eq(visitor_a)
    expect(incident.current_subject_id).to eq(visitor_b)

    report_hash = report.to_h
    visitor_summary = report_hash[:visitors].first
    expect(visitor_summary[:id]).to eq(visitor_a)
    expect(visitor_summary[:current_identifier]).to eq('card-9')
    expect(visitor_summary[:identities].map { |identity| identity[:value] })
      .to eq(['card-7', visitor_a, 'card-9'])

    # One adapter read per requested session, with no broad feature read.
    expect(operation_logger.count(:get)).to eq(2)
    expect(operation_logger.count(:get_multi)).to eq(0)
    expect(operation_logger.count(:get_all)).to eq(0)

    visitor_a_actor = registration_book.visitor(visitor_a).actor
    expect(visitor_a_actor.flipper_id).to eq('card-9')
    expect(visitor_a_actor.previous_flipper_ids).to eq(['card-7', visitor_a])

    expect(reconciler.eligible?(matinee, visitor_a)).to be(true)
    expect(reconciler.eligible?(evening, visitor_a)).to be(true)
    expect(reconciler.eligible?(workshop, visitor_a)).to be(false)

    # The reused short value still resolves at the identifier/Flipper level to
    # its current holder, while B's canonical formal number is unrelated.
    expect(flipper.enabled?(matinee, Flipper::Actor.new('card-7'))).to be(true)
    expect(flipper.enabled?(matinee, Flipper::Actor.new(visitor_b))).to be(false)
    expect(flipper.enabled?(workshop, Flipper::Actor.new(visitor_b))).to be(true)
  end

  it 'can reconcile the current holder using only the relevant sessions' do
    operation_logger.reset

    report = reconciler.reconcile(
      visitor_ids: [visitor_b],
      session_ids: [matinee, workshop]
    )

    expect(report.session_report(matinee).matches_by_visitor[visitor_b]).to eq(['card-7'])
    expect(report.session_report(workshop).matches_by_visitor[visitor_b]).to eq([visitor_b])
    expect(operation_logger.count(:get)).to eq(2)
    expect(operation_logger.count(:get_all)).to eq(0)
  end

  it 'withdraws consent from one session while preserving other sessions and visitors' do
    result = reconciler.withdraw(matinee, visitor_a)

    expect(result.removed_values).to match_array(['card-7', visitor_a])
    expect(result.remaining_values).to eq([])
    expect(result.warnings.join(' ')).to include(visitor_b)
    expect(result.warnings.join(' ')).to include('card-7')

    expect(flipper.feature(matinee).actors_value).to eq(Set.new)
    expect(reconciler.eligible?(matinee, visitor_a)).to be(false)
    expect(flipper.enabled?(matinee, Flipper::Actor.new('card-7'))).to be(false)

    # The replacement-card consent for the evening session remains.
    expect(flipper.feature(evening).actors_value).to eq(Set['card-9'])
    expect(reconciler.eligible?(evening, visitor_a)).to be(true)

    # Visitor B's workshop consent and canonical record remain.
    expect(flipper.feature(workshop).actors_value).to eq(Set[visitor_b, visitor_c])
    expect(flipper.enabled?(workshop, Flipper::Actor.new(visitor_b))).to be(true)
    expect(flipper.enabled?(workshop, Flipper::Actor.new(visitor_c))).to be(true)
  end

  it 'keeps normal direct registration working with one current identifier' do
    expect(flipper.enabled?(workshop, Flipper::Actor.new(visitor_c))).to be(true)
    expect(flipper.feature(workshop).actors_value).to eq(Set[visitor_b, visitor_c])

    direct_registration = registration_book.register(
      submission_id: 'registration-direct-99',
      visitor_id: 'visitor-99',
      identifier: 'visitor-99',
      kind: :formal_number
    )
    expect(direct_registration).not_to be_duplicate

    reconciler.record_consent('tour-direct', 'visitor-99')
    expect(flipper.enabled?('tour-direct', Flipper::Actor.new('visitor-99'))).to be(true)
    expect(flipper.feature('tour-direct').actors_value).to eq(Set['visitor-99'])
  end

  it 'bounds reconciliation reads by requested sessions rather than visitors or activities' do
    500.times do |index|
      flipper.enable_actor("many-activity-#{index}", Flipper::Actor.new("User;#{index}"))
    end
    operation_logger.reset

    visitor_ids = (1..25).map { |index| "visitor-#{index}" }
    session_ids = %w[relevant-session-1 relevant-session-2 relevant-session-3]
    report = reconciler.reconcile(visitor_ids: visitor_ids, session_ids: session_ids)

    expect(report.session_read_count).to eq(3)
    expect(operation_logger.count(:get)).to eq(3)
    expect(operation_logger.count(:get_multi)).to eq(0)
    expect(operation_logger.count(:get_all)).to eq(0)
  end
end
