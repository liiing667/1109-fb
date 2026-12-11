module BusinessTime
  module Pause
    class CaseRecord
      attr_reader :id, :user_id, :accepted_at, :calendar_version_id,
                  :required_seconds, :status, :attributes

      def initialize(attributes = {})
        @id = attributes.fetch(:id)
        @user_id = attributes[:user_id].to_s
        @accepted_at = attributes.fetch(:accepted_at)
        @calendar_version_id = attributes.fetch(:calendar_version_id)
        @required_seconds = attributes.fetch(:required_seconds).to_i
        @status = attributes[:status] || 'open'
        @attributes = attributes
      end

      def accepted_epoch
        TimeConversion.epoch(@accepted_at)
      end

      def to_h
        {
          'id' => id,
          'user_id' => user_id,
          'accepted_at' => TimeConversion.iso(accepted_epoch),
          'calendar_version_id' => calendar_version_id,
          'required_seconds' => required_seconds,
          'status' => status
        }
      end

      def self.from_h(hash)
        new(
          id: hash['id'],
          user_id: hash['user_id'],
          accepted_at: hash['accepted_at'],
          calendar_version_id: hash['calendar_version_id'],
          required_seconds: hash['required_seconds'],
          status: hash['status']
        )
      end
    end

    class PauseRecord
      attr_reader :id, :case_id, :user_id, :round, :started_at, :ended_at,
                  :idempotency_key, :duplicate_of, :note

      def initialize(attributes = {})
        @id = attributes.fetch(:id)
        @case_id = attributes.fetch(:case_id)
        @user_id = attributes[:user_id].to_s
        @round = attributes[:round].to_i
        @started_at = attributes.fetch(:started_at)
        @ended_at = attributes.fetch(:ended_at)
        @idempotency_key = attributes[:idempotency_key] || id
        @duplicate_of = attributes[:duplicate_of]
        @note = attributes[:note].to_s
      end

      def start_epoch
        TimeConversion.epoch(@started_at)
      end

      def end_epoch
        TimeConversion.epoch(@ended_at)
      end

      def interval
        Interval.new(start_epoch, end_epoch)
      end

      def to_h
        {
          'id' => id,
          'case_id' => case_id,
          'user_id' => user_id,
          'round' => round,
          'started_at' => TimeConversion.iso(start_epoch),
          'ended_at' => TimeConversion.iso(end_epoch),
          'idempotency_key' => idempotency_key,
          'duplicate_of' => duplicate_of,
          'note' => note
        }
      end

      def self.from_h(hash)
        new(
          id: hash['id'],
          case_id: hash['case_id'],
          user_id: hash['user_id'],
          round: hash['round'],
          started_at: hash['started_at'],
          ended_at: hash['ended_at'],
          idempotency_key: hash['idempotency_key'],
          duplicate_of: hash['duplicate_of'],
          note: hash['note']
        )
      end
    end

    class WorkSegment
      attr_reader :id, :case_id, :user_id, :started_at, :ended_at

      def initialize(attributes = {})
        @id = attributes.fetch(:id)
        @case_id = attributes.fetch(:case_id)
        @user_id = attributes[:user_id].to_s
        @started_at = attributes.fetch(:started_at)
        @ended_at = attributes.fetch(:ended_at)
      end

      def start_epoch
        TimeConversion.epoch(@started_at)
      end

      def end_epoch
        TimeConversion.epoch(@ended_at)
      end

      def interval
        Interval.new(start_epoch, end_epoch)
      end

      def to_h
        {
          'id' => id,
          'case_id' => case_id,
          'user_id' => user_id,
          'started_at' => TimeConversion.iso(start_epoch),
          'ended_at' => TimeConversion.iso(end_epoch)
        }
      end

      def self.from_h(hash)
        new(
          id: hash['id'],
          case_id: hash['case_id'],
          user_id: hash['user_id'],
          started_at: hash['started_at'],
          ended_at: hash['ended_at']
        )
      end
    end

    class NotificationEvent
      attr_reader :id, :case_id, :kind, :scheduled_at, :sent_at,
                  :idempotency_key, :calendar_version_id,
                  :calculated_deadline_at, :note

      def initialize(attributes = {})
        @id = attributes.fetch(:id)
        @case_id = attributes.fetch(:case_id)
        @kind = attributes.fetch(:kind)
        @scheduled_at = attributes[:scheduled_at] || attributes[:sent_at]
        @sent_at = attributes.fetch(:sent_at)
        @idempotency_key = attributes[:idempotency_key] || id
        @calendar_version_id = attributes[:calendar_version_id]
        @calculated_deadline_at = attributes[:calculated_deadline_at]
        @note = attributes[:note].to_s
      end

      def scheduled_epoch
        TimeConversion.epoch(@scheduled_at)
      end

      def sent_epoch
        TimeConversion.epoch(@sent_at)
      end

      def calculated_deadline_epoch
        @calculated_deadline_at.nil? ? nil : TimeConversion.epoch(@calculated_deadline_at)
      end

      def to_h
        {
          'id' => id,
          'case_id' => case_id,
          'kind' => kind,
          'scheduled_at' => TimeConversion.iso(scheduled_epoch),
          'sent_at' => TimeConversion.iso(sent_epoch),
          'idempotency_key' => idempotency_key,
          'calendar_version_id' => calendar_version_id,
          'calculated_deadline_at' => calculated_deadline_at.nil? ? nil : TimeConversion.iso(calculated_deadline_epoch),
          'note' => note
        }
      end

      def self.from_h(hash)
        new(
          id: hash['id'],
          case_id: hash['case_id'],
          kind: hash['kind'],
          scheduled_at: hash['scheduled_at'],
          sent_at: hash['sent_at'],
          idempotency_key: hash['idempotency_key'],
          calendar_version_id: hash['calendar_version_id'],
          calculated_deadline_at: hash['calculated_deadline_at'],
          note: hash['note']
        )
      end
    end

    # Minimal transactional-looking repository seam.  The hash serialization
    # stands in for the database row replay used by the acceptance audit.
    class Database
      attr_reader :cases, :pauses, :work_segments, :notifications

      def initialize
        @cases = {}
        @pauses = []
        @work_segments = []
        @notifications = []
      end

      def add_case(record)
        @cases[record.id] = record
        record
      end

      def add_pause(record)
        @pauses << record
        record
      end

      def add_work_segment(record)
        @work_segments << record
        record
      end

      def add_notification(record)
        @notifications << record
        record
      end

      def find_case(id)
        @cases[id] || raise(KeyError, "unknown case #{id.inspect}")
      end

      def pauses_for_case(case_id)
        @pauses.reject { |pause| pause.case_id != case_id }
      end

      def pause_intervals_for_case(case_id)
        Interval.union(pauses_for_case(case_id).map(&:interval))
      end

      def work_segments_for_case(case_id)
        @work_segments.reject { |segment| segment.case_id != case_id }
      end

      def notifications_for_case(case_id)
        @notifications.reject { |notification| notification.case_id != case_id }
      end

      def to_h
        {
          'cases' => @cases.values.map(&:to_h),
          'pauses' => @pauses.map(&:to_h),
          'work_segments' => @work_segments.map(&:to_h),
          'notifications' => @notifications.map(&:to_h)
        }
      end

      def self.from_h(hash)
        db = new
        Array(hash['cases']).each { |item| db.add_case(CaseRecord.from_h(item)) }
        Array(hash['pauses']).each { |item| db.add_pause(PauseRecord.from_h(item)) }
        Array(hash['work_segments']).each { |item| db.add_work_segment(WorkSegment.from_h(item)) }
        Array(hash['notifications']).each { |item| db.add_notification(NotificationEvent.from_h(item)) }
        db
      end

      def to_json(*args)
        require 'json'
        JSON.generate(to_h, *args)
      end

      def self.from_json(json)
        require 'json'
        from_h(JSON.parse(json))
      end
    end
  end
end
