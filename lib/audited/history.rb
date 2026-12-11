# frozen_string_literal: true

module Audited
  # Read-only reconstruction and coverage reporting for historical audit points.
  #
  # The report never saves, updates, creates, or destroys an audited record.
  # It uses audit rows as the source of truth and keeps current database values
  # separate from the historical attributes being reviewed.
  module History
    class Preview
      attr_reader :request, :audit, :chain, :attributes, :record, :current_record,
                  :coverage, :replay_plan, :warnings

      def initialize(request:, audit:, chain:, attributes:, record:, current_record:,
                     coverage:, replay_plan:, warnings:)
        @request = request
        @audit = audit
        @chain = chain
        @attributes = attributes
        @record = record
        @current_record = current_record
        @coverage = coverage
        @replay_plan = replay_plan
        @warnings = warnings
      end

      def complete?
        coverage[:status] == "complete"
      end
      alias exact? complete?

      def partial?
        coverage[:status] == "partial"
      end

      def unavailable?
        coverage[:status] == "unavailable"
      end

      def preview?
        true
      end

      def persisted?
        false
      end

      def to_h
        {
          uid: request[:uid],
          auditable_type: audit&.auditable_type || request[:auditable_type],
          auditable_id: audit&.auditable_id || request[:auditable_id],
          audit_id: audit&.id,
          requested_version: request[:version],
          resolved_version: coverage[:resolved_version],
          status: coverage[:status],
          complete: complete?,
          coverage: coverage,
          attributes: attributes.to_h,
          replay_plan: replay_plan,
          warnings: warnings
        }
      end

      def inspect
        "#<Audited::History::Preview status=#{coverage[:status]} " \
          "auditable=#{coverage[:auditable_type]}:#{coverage[:auditable_id]} " \
          "audit_id=#{audit&.id}>"
      end
    end

    class Batch
      include Enumerable

      attr_reader :previews

      def initialize(previews)
        @previews = previews
      end

      def each(&block)
        previews.each(&block)
      end

      def size
        previews.size
      end

      def complete?
        previews.all?(&:complete?)
      end

      def to_a
        previews
      end

      def to_h
        { previews: previews.map(&:to_h) }
      end
    end

    module_function

    def preview(request = {})
      normalized = normalize_request(request)
      audit = resolve_audit(normalized)

      return unavailable_preview(normalized) unless audit

      chain = epoch_chain(audit)
      reconstructed = Audited.audit_class.reconstruct_attributes(chain)
      resolved_version = reconstructed.delete(:audit_version) || audit.version
      attributes = ActiveSupport::HashWithIndifferentAccess.new(reconstructed)

      klass = constantize(audit.auditable_type)
      record = build_record(klass, audit, attributes)
      current_record = normalized[:include_current] == false ? nil : find_current(klass, audit.auditable_id)
      lifecycle_conflict = later_create?(audit)
      identity_reused = lifecycle_conflict || earlier_create_before_epoch?(chain)
      coverage = build_coverage(
        normalized, audit, chain, attributes, klass, resolved_version, identity_reused, lifecycle_conflict
      )
      replay_plan = build_replay_plan(attributes, current_record, coverage)
      warnings = build_warnings(coverage, identity_reused, lifecycle_conflict)

      Preview.new(
        request: normalized,
        audit: audit,
        chain: chain,
        attributes: attributes,
        record: record,
        current_record: current_record,
        coverage: coverage,
        replay_plan: replay_plan,
        warnings: warnings
      )
    end

    def preview_many(requests)
      Batch.new(Array(requests).map { |request| preview(request) })
    end
    alias batch preview_many

    def preview_audit_ids(audit_ids)
      audits = Audited.audit_class.where(id: audit_ids).to_a
      preview_many(audits)
    end

    def normalize_request(request)
      if request.respond_to?(:audited_changes) && request.respond_to?(:version) && !request.is_a?(Hash)
        request = { audit: request }
      elsif request.respond_to?(:to_h) && !request.is_a?(Hash)
        request = request.to_h
      end

      normalized = {}
      request.each { |key, value| normalized[key.to_sym] = value }

      if normalized[:auditable].respond_to?(:class)
        model = normalized.delete(:auditable)
        normalized[:auditable_type] ||= model.class.name
        normalized[:auditable_id] ||= model.id
      end

      if normalized[:version].is_a?(String) && normalized[:version] =~ /\A\d+\z/
        normalized[:version] = normalized[:version].to_i
      end

      normalized[:preview] = true unless normalized.key?(:preview)
      normalized
    end

    def resolve_audit(request)
      audit_class = Audited.audit_class

      return request[:audit] if request[:audit]
      return audit_class.find_by(id: request[:audit_id]) if request[:audit_id]

      auditable_type = request[:auditable_type]
      auditable_id = request[:auditable_id]
      scope = audit_class.auditable_finder(auditable_id, auditable_type)

      if request[:at]
        return scope.where("created_at <= ?", request[:at])
                   .order(created_at: :desc, id: :desc)
                   .first
      end

      if request[:version]
        exact = scope.where(version: request[:version]).order(id: :desc).first
        return exact if exact

        # After retention compaction, a requested original version can be inside
        # a merged checkpoint whose retained version is the segment boundary.
        return scope.where("version >= ?", request[:version])
                    .order(version: :asc, id: :asc)
                    .first
      end

      nil
    end

    def epoch_chain(audit)
      scope = audit.class.auditable_finder(audit.auditable_id, audit.auditable_type)
      prefix = scope.where("id <= ?", audit.id).order(id: :asc).to_a

      start_index = 0
      prefix.each_with_index do |candidate, index|
        start_index = index if epoch_boundary?(candidate)
      end

      chain = prefix[start_index..] || []
      chain << audit unless chain.include?(audit)
      chain.uniq { |item| item.id }
    end

    def epoch_boundary?(audit)
      return true if audit.action.to_s == "create"

      metadata = audit.class.merge_metadata(audit)
      metadata["actions"].to_a.include?("create") && metadata["from_version"].to_i <= 1
    end

    def later_create?(audit)
      audit.class.auditable_finder(audit.auditable_id, audit.auditable_type)
          .where("id > ?", audit.id)
          .where(action: "create")
          .exists?
    end

    def earlier_create_before_epoch?(chain)
      first_audit = chain.first
      return false unless first_audit

      first_audit.class.auditable_finder(first_audit.auditable_id, first_audit.auditable_type)
                 .where("id < ?", first_audit.id)
                 .where(action: "create")
                 .exists?
    end

    def constantize(class_name)
      return nil if class_name.blank?
      class_name.safe_constantize
    end

    def build_record(klass, audit, attributes)
      return nil unless klass

      record = klass.new
      record.id = audit.auditable_id if record.respond_to?(:id=) && audit.auditable_id.present?
      Audited.audit_class.assign_revision_attributes(record, attributes)
      record.audit_version = audit.version if record.respond_to?(:audit_version=)
      record
    end

    def find_current(klass, auditable_id)
      return nil unless klass && auditable_id.present?
      klass.find_by(id: auditable_id)
    end

    def build_coverage(request, audit, chain, attributes, klass, resolved_version,
                       identity_reused, lifecycle_conflict)
      segments = chain.map { |item| segment_info(item) }
      covered_versions = segments.flat_map { |segment| segment[:versions] }.uniq.sort
      expected_versions = (1..audit.version).to_a
      missing_versions = if has_baseline? || identity_reused
                           []
                         else
                           expected_versions - covered_versions
                         end
      expected_attributes = audited_columns(klass)
      confirmed_attributes = attributes.keys.map(&:to_s)
      missing_attributes = expected_attributes - confirmed_attributes
      table_columns = klass.respond_to?(:column_names) ? klass.column_names.map(&:to_s) : []
      unknown_attributes = table_columns.any? ? confirmed_attributes - table_columns : []
      has_baseline = has_baseline?(chain, segments)

      requested_version = request[:version]
      requested_exact_audit = requested_version.nil? || requested_version == audit.version
      requested_version_covered = requested_version.nil? ||
        covered_versions.include?(requested_version.to_i)
      legacy_merge = segments.any? { |segment| segment[:legacy_merged] }

      reasons = []
      reasons << "missing_versions" if missing_versions.any?
      reasons << "missing_attributes" if missing_attributes.any?
      reasons << "missing_baseline" unless has_baseline
      reasons << "legacy_merge_provenance" if legacy_merge
      reasons << "merged_requested_version" if requested_version && !requested_exact_audit
      reasons << "requested_version_not_retained" if requested_version && !requested_version_covered

      status = reasons.empty? ? "complete" : "partial"

      {
        status: status,
        reasons: reasons,
        auditable_type: audit.auditable_type,
        auditable_id: audit.auditable_id,
        target_audit_id: audit.id,
        target_version: audit.version,
        resolved_version: resolved_version,
        requested_version: requested_version,
        requested_exact_audit: requested_exact_audit,
        requested_version_covered: requested_version_covered,
        as_of_version: audit.version,
        lifecycle_start_audit_id: chain.first&.id,
        retained_audit_ids: chain.map(&:id),
        segments: segments,
        covered_versions: covered_versions,
        expected_versions: expected_versions,
        missing_versions: missing_versions,
        covered_attributes: confirmed_attributes,
        expected_attributes: expected_attributes,
        missing_attributes: missing_attributes,
        unknown_attributes: unknown_attributes,
        has_baseline: has_baseline,
        identity_reused: identity_reused,
        lifecycle_conflict: lifecycle_conflict,
        exact_item_reconstruction: status == "complete"
      }
    end

    def has_baseline?(chain, segments)
      chain.any? { |item| item.action.to_s == "create" } ||
        segments.any? { |segment| segment[:actions].include?("create") }
    end

    def segment_info(audit)
      metadata = audit.class.merge_metadata(audit)
      legacy_merged = audit.comment.to_s.include?(Audited::Audit::COMBINED_AUDIT_NOTICE) && metadata.empty?

      {
        audit_id: audit.id,
        version: audit.version,
        action: audit.action,
        merged: metadata.any? || legacy_merged,
        legacy_merged: legacy_merged,
        versions: metadata["versions"] || [audit.version],
        actions: metadata["actions"] || [audit.action],
        from_version: metadata["from_version"] || audit.version,
        to_version: metadata["to_version"] || audit.version,
        entry_kinds: metadata["entries"] || {}
      }
    end

    def audited_columns(klass)
      return klass.audited_columns.map(&:to_s) if klass.respond_to?(:audited_columns)
      []
    end

    def build_replay_plan(attributes, current_record, coverage)
      columns = current_record.class.respond_to?(:column_names) ? current_record.class.column_names.map(&:to_s) : []
      changes = attributes.each_with_object([]) do |(attribute, target_value), result|
        next unless columns.include?(attribute.to_s)

        current_value = current_record[attribute]
        next if values_equal?(current_value, target_value)

        result << {
          attribute: attribute.to_s,
          from: current_value,
          to: target_value
        }
      end

      action = if current_record.nil?
                 :create
               elsif coverage[:lifecycle_conflict]
                 :conflicting_lifecycle
               elsif changes.empty?
                 :noop
               else
                 :update
               end

      {
        action: action,
        changes: changes,
        restore_requires_write: action != :noop,
        preview_write_performed: false
      }
    end

    def values_equal?(current_value, target_value)
      return true if current_value.nil? && target_value.nil?
      return false if current_value.nil? || target_value.nil?
      current_value == target_value
    end

    def build_warnings(coverage, identity_reused, lifecycle_conflict)
      warnings = []
      if coverage[:status] == "partial"
        warnings << "The historical point is only partially covered; inspect coverage " \
                    "for the exact retained versions and attributes."
      end
      if lifecycle_conflict
        warnings << "The auditable identifier has a later create lifecycle. The current " \
                    "row is not the same registration as the target audit."
      elsif identity_reused
        warnings << "The auditable identifier has earlier create lifecycles; the selected " \
                    "chain is separated by its create boundary."
      end
      warnings
    end

    def unavailable_preview(request)
      coverage = {
        status: "unavailable",
        reasons: ["target_not_found"],
        auditable_type: request[:auditable_type],
        auditable_id: request[:auditable_id],
        requested_version: request[:version],
        exact_item_reconstruction: false
      }

      Preview.new(
        request: request,
        audit: nil,
        chain: [],
        attributes: ActiveSupport::HashWithIndifferentAccess.new,
        record: nil,
        current_record: nil,
        coverage: coverage,
        replay_plan: {
          action: :unavailable,
          changes: [],
          restore_requires_write: false,
          preview_write_performed: false
        },
        warnings: ["No persisted audit matches the requested historical point."]
      )
    end
  end
end
