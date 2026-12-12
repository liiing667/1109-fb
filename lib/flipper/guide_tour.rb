require 'set'
require 'flipper/actor'

module Flipper
  # Application-level reconciliation for a festival guide program.
  #
  # Flipper stores consent against the identifier presented at the time an
  # actor is enabled. The guide-tour domain therefore keeps the registration
  # and card lifecycle beside the feature gates:
  #
  #   * an on-site card number can be the first pilot identity;
  #   * a formal visitor number can be registered later;
  #   * a replacement card can introduce another current short number;
  #   * a short number can be retired and reissued to another visitor.
  #
  # `Reconciler` only reads the explicitly requested sessions. It does not call
  # `features`, `get_all`, or `get_multi`; one `actors_value` read is made per
  # relevant session and all relevant visitors are matched against that snapshot.
  module GuideTour
    class Error < StandardError; end

    # One ownership interval for an identifier value. The same short value can
    # have several records when a physical card/number is reissued.
    class Identity
      attr_reader :value, :subject_id, :kind, :issued_at, :retired_at,
                  :reissued_to_id

      def initialize(value:, subject_id:, kind: :onsite_card, issued_at: nil,
                     retired_at: nil, reissued_to_id: nil)
        raise ArgumentError, 'identity value is required' if value.nil? || value.to_s.empty?
        raise ArgumentError, 'subject_id is required' if subject_id.nil? || subject_id.to_s.empty?

        @value = value.to_s
        @subject_id = subject_id.to_s
        @kind = kind.to_sym
        @issued_at = issued_at
        @retired_at = retired_at
        @reissued_to_id = reissued_to_id.to_s if reissued_to_id
      end

      def active?
        @retired_at.nil?
      end

      def retire!(at = nil, reissued_to_id = nil)
        @retired_at = at
        @reissued_to_id = reissued_to_id.to_s if reissued_to_id
        self
      end

      def ==(other)
        other.is_a?(Identity) &&
          value == other.value &&
          subject_id == other.subject_id &&
          kind == other.kind
      end
      alias eql? ==

      def hash
        [value, subject_id, kind].hash
      end

      def to_h
        {
          value: value,
          subject_id: subject_id,
          kind: kind,
          active: active?,
          issued_at: issued_at,
          retired_at: retired_at,
          reissued_to_id: reissued_to_id,
        }
      end
    end

    # A real registration submission. `submission_id` makes retries idempotent.
    class Registration
      attr_reader :submission_id, :subject_id, :identifier_value, :kind,
                  :submitted_at

      def initialize(submission_id:, subject_id:, identifier:,
                     kind: :onsite_card, submitted_at: nil)
        raise ArgumentError, 'submission_id is required' if submission_id.nil? || submission_id.to_s.empty?
        raise ArgumentError, 'subject_id is required' if subject_id.nil? || subject_id.to_s.empty?

        @submission_id = submission_id.to_s
        @subject_id = subject_id.to_s
        @identifier_value = identifier.to_s
        @kind = kind.to_sym
        @submitted_at = submitted_at
      end

      def to_h
        {
          submission_id: submission_id,
          subject_id: subject_id,
          identifier: identifier_value,
          kind: kind,
          submitted_at: submitted_at,
        }
      end
    end

    # The canonical visitor and every identifier interval known to the registry.
    class Visitor
      attr_reader :id, :identities
      attr_accessor :name

      def initialize(id:, name: nil, identities: [])
        @id = id.to_s
        @name = name
        @identities = Array(identities)
      end

      def add_identity(identity)
        @identities << identity unless @identities.include?(identity)
        identity
      end

      def current_identity
        @identities.reverse.find(&:active?) || @identities.last
      end

      def current_value
        current_identity&.value || id
      end

      def identifier_values
        @identities.map(&:value).uniq
      end

      def previous_identifier_values
        identifier_values - [current_value]
      end

      # Builds the Flipper actor used by the ordinary read path. The current
      # number is first; former card/formal/replacement values are history.
      def actor
        Flipper::Actor.new(current_value,
                           previous_flipper_ids: previous_identifier_values)
      end

      def identity_for(value)
        @identities.detect { |identity| identity.value == value.to_s }
      end

      def to_h
        {
          id: id,
          name: name,
          current_identifier: current_value,
          identities: @identities.map(&:to_h),
        }
      end
    end

    # In-memory registration and card-lifecycle book. A production application
    # can persist the same records in its own tables; the reconciler only needs
    # these read methods plus the Flipper adapter records.
    class RegistrationBook
      attr_reader :registrations, :visitors, :identities

      def initialize
        @registrations = {}
        @visitors = {}
        @identities = []
      end

      def visitor(id)
        @visitors[id.to_s]
      end

      def register(submission_id:, visitor_id:, identifier:,
                  kind: :onsite_card, name: nil, submitted_at: nil)
        token = submission_id.to_s
        if (existing = @registrations[token])
          return RegistrationResult.new(existing, true)
        end

        visitor = ensure_visitor(visitor_id, name)
        registration = Registration.new(
          submission_id: token,
          subject_id: visitor.id,
          identifier: identifier,
          kind: kind,
          submitted_at: submitted_at
        )
        @registrations[token] = registration

        identity = find_identity(visitor.id, identifier) ||
          Identity.new(
            value: identifier,
            subject_id: visitor.id,
            kind: kind,
            issued_at: submitted_at
          )
        add_identity_record(identity)
        visitor.add_identity(identity)

        RegistrationResult.new(registration, false)
      end

      # A normal card replacement: the old card is retired and a new short
      # number becomes the visitor's current identifier.
      def replace_card(visitor_id:, old_value:, new_value:,
                       issued_at: nil, retired_at: nil)
        visitor = ensure_visitor(visitor_id)
        old_identity = find_identity(visitor.id, old_value)
        old_identity&.retire!(retired_at || issued_at)

        identity = Identity.new(
          value: new_value,
          subject_id: visitor.id,
          kind: :replacement_card,
          issued_at: issued_at
        )
        add_identity_record(identity)
        visitor.add_identity(identity)
        identity
      end

      # A short value is recycled and issued to a different visitor. The old
      # ownership interval is retained so historical Flipper records can still
      # be explained.
      def reissue_identifier(value:, from_visitor_id:, to_visitor_id:,
                             issued_at: nil)
        old_identity = find_identity(from_visitor_id, value)
        old_identity&.retire!(issued_at, to_visitor_id)

        visitor = ensure_visitor(to_visitor_id)
        identity = @identities.find do |record|
          record.value == value.to_s &&
            record.subject_id == visitor.id &&
            record.kind == :reissued_card
        end || Identity.new(
          value: value,
          subject_id: visitor.id,
          kind: :reissued_card,
          issued_at: issued_at
        )
        add_identity_record(identity)
        visitor.add_identity(identity)
        identity
      end

      def current_owner(value)
        active = @identities.select do |identity|
          identity.value == value.to_s && identity.active?
        end
        return nil if active.empty?

        visitor(active.last.subject_id) || ensure_visitor(active.last.subject_id)
      end

      def historical_owner_ids(value)
        @identities.select { |identity| identity.value == value.to_s }
          .map(&:subject_id)
          .uniq
      end

      private

      def ensure_visitor(id, name = nil)
        id = id.to_s
        visitor = @visitors[id]
        if visitor.nil?
          visitor = Visitor.new(id: id, name: name)
          @visitors[id] = visitor
        elsif name && visitor.name.nil?
          visitor.name = name
        end
        visitor
      end

      def find_identity(subject_id, value)
        @identities.reverse.detect do |identity|
          identity.subject_id == subject_id.to_s && identity.value == value.to_s
        end
      end

      def add_identity_record(identity)
        @identities << identity unless @identities.include?(identity)
      end
    end

    # Result of a registration call. `duplicate?` is true when the same
    # submission token was retried.
    class RegistrationResult
      attr_reader :registration

      def initialize(registration, duplicate)
        @registration = registration
        @duplicate = duplicate
      end

      def duplicate?
        @duplicate
      end
    end

    # One festival session/shift. Each session maps to its own Flipper
    # feature so consent is scoped to that shift. By default the requested
    # session id itself is the feature key; pass `feature_name` when the
    # application needs an explicit namespace or a persisted feature slug.
    class Session
      attr_reader :id, :feature_name, :shift

      def initialize(id:, feature_name: nil, shift: nil)
        @id = id.to_s
        @feature_name = (feature_name || @id).to_s
        @shift = shift&.to_s
      end
    end

    # A stored short identifier whose historical owner differs from its current
    # owner. This is the record-level explanation of the card-number collision.
    class ReusedIdentifierIncident
      attr_reader :session_id, :feature_name, :identifier,
                  :historical_subject_id, :current_subject_id

      def initialize(session:, identifier:, historical_subject_id:,
                     current_subject_id:)
        @session_id = session.id
        @feature_name = session.feature_name
        @identifier = identifier.to_s
        @historical_subject_id = historical_subject_id.to_s
        @current_subject_id = current_subject_id.to_s
      end

      def to_h
        {
          session_id: session_id,
          feature_name: feature_name,
          identifier: identifier,
          historical_subject_id: historical_subject_id,
          current_subject_id: current_subject_id,
        }
      end
    end

    # Reconciliation result for one requested session.
    class SessionReport
      attr_reader :session, :stored_values, :matches_by_visitor, :incidents

      def initialize(session, stored_values, matches_by_visitor, incidents)
        @session = session
        @stored_values = stored_values.to_set
        @matches_by_visitor = matches_by_visitor
        @incidents = incidents
      end

      def affected_visitor_ids
        @matches_by_visitor.select { |_visitor_id, values| values.any? }.keys
      end

      def affected?
        affected_visitor_ids.any? || @incidents.any?
      end

      def to_h
        {
          session_id: session.id,
          feature_name: session.feature_name,
          shift: session.shift,
          affected: affected?,
          stored_identifiers: @stored_values.to_a.sort,
          matches_by_visitor: @matches_by_visitor,
          incidents: @incidents.map(&:to_h),
        }
      end
    end

    # Bounded reconciliation result for the requested visitors and sessions.
    class ReconciliationReport
      attr_reader :visitor_ids, :visitor_summaries, :session_reports,
                  :incidents, :session_read_count

      def initialize(visitor_ids:, visitor_summaries: [], session_reports:,
                     session_read_count:)
        @visitor_ids = visitor_ids.map(&:to_s)
        @visitor_summaries = visitor_summaries
        @session_reports = session_reports
        @session_read_count = session_read_count
        @incidents = @session_reports.flat_map(&:incidents)
      end

      def affected_session_ids
        @session_reports.select(&:affected?).map { |report| report.session.id }
      end

      def session_report(session_id)
        @session_reports.detect { |report| report.session.id == session_id.to_s }
      end

      def matches_for_visitor(visitor_id)
        @session_reports.each_with_object({}) do |report, result|
          result[report.session.id] =
            report.matches_by_visitor[visitor_id.to_s] || []
        end
      end

      def to_h
        {
          visitor_ids: @visitor_ids,
          visitors: @visitor_summaries,
          affected_session_ids: affected_session_ids,
          session_read_count: @session_read_count,
          incidents: @incidents.map(&:to_h),
          sessions: @session_reports.map(&:to_h),
        }
      end
    end

    # Outcome of withdrawing one visitor from exactly one session feature.
    class WithdrawalResult
      attr_reader :session_id, :feature_name, :removed_values,
                  :remaining_values, :warnings

      def initialize(session:, removed_values:, remaining_values:, warnings:)
        @session_id = session.id
        @feature_name = session.feature_name
        @removed_values = removed_values
        @remaining_values = remaining_values
        @warnings = warnings
      end

      def to_h
        {
          session_id: session_id,
          feature_name: feature_name,
          removed_values: removed_values,
          remaining_values: remaining_values,
          warnings: warnings,
        }
      end
    end

    # Coordinates registration/card history with real Flipper eligibility and
    # activity records.
    class Reconciler
      def initialize(flipper, registration_book)
        @flipper = flipper
        @book = registration_book
      end

      attr_reader :flipper, :book

      # Record consent through the normal Flipper actor entry point. When
      # `identifier` is omitted, the visitor's current identifier is used.
      def record_consent(session_id, visitor_id = nil, identifier: nil)
        session = Session.new(id: session_id)
        actor = if identifier
          Flipper::Actor.new(identifier.to_s)
        else
          visitor = @book.visitor(visitor_id)
          raise ArgumentError, "unknown visitor #{visitor_id.inspect}" if visitor.nil?
          visitor.actor
        end

        @flipper.enable_actor(session.feature_name, actor)
        actor
      end

      # Reconcile only the supplied visitors and sessions. Each session causes
      # at most one adapter read for its actor set; matching is done in memory.
      def reconcile(visitor_ids:, session_ids:)
        requested_visitors = Array(visitor_ids).map(&:to_s).uniq
        requested_sessions = Array(session_ids).map(&:to_s).uniq

        reports = requested_sessions.map do |session_id|
          reconcile_session(session_id, requested_visitors)
        end

        visitor_summaries = requested_visitors.map do |visitor_id|
          visitor = @book.visitor(visitor_id)
          visitor&.to_h
        end.compact

        ReconciliationReport.new(
          visitor_ids: requested_visitors,
          visitor_summaries: visitor_summaries,
          session_reports: reports,
          session_read_count: requested_sessions.size
        )
      end

      # Ordinary eligibility recheck for the visitor's current and known former
      # identifiers. This keeps the normal single-feature read path.
      def eligible?(session_id, visitor_id)
        session = Session.new(id: session_id)
        visitor = @book.visitor(visitor_id)
        raise ArgumentError, "unknown visitor #{visitor_id.inspect}" if visitor.nil?

        @flipper.enabled?(session.feature_name, visitor.actor)
      end

      # Withdraw the visitor's known identifiers from one session only. Other
      # session features and other visitors' canonical records are untouched.
      # If a removed short value is currently assigned to another visitor, the
      # warning makes the shared identifier-level storage effect explicit.
      def withdraw(session_id, visitor_id)
        session = Session.new(id: session_id)
        visitor = @book.visitor(visitor_id)
        raise ArgumentError, "unknown visitor #{visitor_id.inspect}" if visitor.nil?

        feature = @flipper.feature(session.feature_name)
        before = feature.actors_value

        @flipper.disable_actor(session.feature_name, visitor.actor)

        after = feature.actors_value
        removed = (before - after).to_a.sort
        warnings = removed.map do |value|
          owner = @book.current_owner(value)
          if owner && owner.id != visitor.id
            warning = "identifier #{value} is currently owned by #{owner.id}; " \
              "Flipper's actor set has one record for that value, so withdrawing " \
              "it also removes the current holder's access to #{session.feature_name}"
            warning
          end
        end.compact

        WithdrawalResult.new(
          session: session,
          removed_values: removed,
          remaining_values: after.to_a.sort,
          warnings: warnings
        )
      end

      private

      def reconcile_session(session_id, visitor_ids)
        session = Session.new(id: session_id)
        stored_values = @flipper.feature(session.feature_name).actors_value
        matches_by_visitor = {}
        incidents = []

        visitor_ids.each do |visitor_id|
          visitor = @book.visitor(visitor_id)
          next if visitor.nil?

          matched = visitor.identifier_values.select do |value|
            stored_values.include?(value)
          end
          matches_by_visitor[visitor.id] = matched

          matched.each do |value|
            current_owner = @book.current_owner(value)
            historical_owners = @book.historical_owner_ids(value)
            if current_owner && current_owner.id != visitor.id &&
               historical_owners.include?(visitor.id)
              incidents << ReusedIdentifierIncident.new(
                session: session,
                identifier: value,
                historical_subject_id: visitor.id,
                current_subject_id: current_owner.id
              )
            end
          end
        end

        SessionReport.new(session, stored_values, matches_by_visitor, incidents)
      end
    end
  end
end
