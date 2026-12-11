# frozen_string_literal: true

module ActiveRecord
  module Import
    class Result
      # Generated numbers in original source position order. Unlike +ids+,
      # this is derived from reconciled receipts and never uses database
      # return order as the positional mapping.
      def aligned_ids
        Array(receipts).sort_by(&:position).map(&:number)
      end

      alias_method :positioned_ids, :aligned_ids

      def receipts_by_position
        Array(receipts).each_with_object({}) do |receipt, by_position|
          by_position[receipt.position] = receipt
        end
      end
    end

    # A single position-aligned import receipt.
    #
    # +position+ is the zero-based position of the source row in the original
    # file/array. A receipt is only +confirmed+ when its generated number can
    # be matched back to exactly one database row using the caller-provided
    # business identity. All other outcomes keep a distinct status instead of
    # borrowing an id from another returned row.
    class Receipt
      CONFIRMED = :confirmed
      UNCONFIRMED = :unconfirmed
      AMBIGUOUS = :ambiguous
      FAILED = :failed
      NOT_ATTEMPTED = :not_attempted

      attr_reader :position, :status, :id, :number, :row, :reason, :source

      def initialize(position:, status:, id: nil, number: nil, row: nil, reason: nil, source: nil)
        @position = position
        @status = status.to_sym
        @id = id
        @number = number || id
        @row = row
        @reason = reason
        @source = source
      end

      def confirmed?
        status == CONFIRMED
      end

      def unconfirmed?
        status == UNCONFIRMED
      end

      def ambiguous?
        status == AMBIGUOUS
      end

      def failed?
        status == FAILED
      end

      def not_attempted?
        status == NOT_ATTEMPTED
      end

      def to_h
        {
          position: position,
          status: status,
          id: id,
          number: number,
          row: row,
          reason: reason,
          source: source
        }
      end

      alias_method :index, :position
      alias_method :internal_number, :number
      alias_method :record, :row
      alias_method :state, :status
    end

    # Normalizes the opt-in receipt options. The business key is composite by
    # default because one external number may legitimately occur in different
    # courses.
    class ReceiptConfig
      attr_reader :key_columns, :number_column, :group_size, :strategy, :collect_errors

      def initialize(options)
        raw = options[:receipts]
        raw = options[:receipt] if raw.nil?
        raw = true if options[:return_receipts] && raw.nil?

        hash = raw.is_a?(Hash) ? raw.dup : {}
        key_source = hash[:key] || hash[:identity] || hash[:match] ||
                     options[:receipt_key] || options[:receipt_identity]
        @key_columns = Array(key_source).map(&:to_s)

        number_source = hash[:number] || hash[:number_column] ||
                        options[:receipt_number] || options[:receipt_primary_key] ||
                        options[:primary_key]
        @number_column = Array(number_source).first.to_s

        @group_size = (hash[:read_back_batch_size] || hash[:group_size] ||
                       options[:read_back_batch_size] || options[:receipt_read_back_batch_size] ||
                       500).to_i
        @group_size = 1 if @group_size < 1
        @strategy = (hash[:strategy] || :auto).to_sym
        @collect_errors = hash.key?(:collect_errors) ? !!hash[:collect_errors] : false
      end
    end

    # Builds receipts by grouping source identities and reading the database
    # back in a small number of set-based queries. It never performs one
    # lookup per source row.
    module Receipts
      extend self

      def config_for(options)
        return nil unless requested?(options)
        ReceiptConfig.new(options)
      end

      def requested?(options)
        options[:receipts] || options[:receipt] || options[:return_receipts] ||
          options[:receipt_key] || options[:receipt_identity]
      end

      def validate_key_columns!(config, column_names)
        available = Array(column_names).map(&:to_s)
        missing = config.key_columns.reject { |column| available.include?(column) }
        if missing.any?
          raise ArgumentError,
                "receipt key columns must be included in the import columns: #{missing.join(', ')}"
        end
      end

      def build_report(model:, connection:, column_names:, rows:, config:, error: nil)
        if config.key_columns.empty?
          return Array(rows).each_with_index.map do |_row, position|
            Receipt.new(position: position, status: Receipt::UNCONFIRMED,
                        reason: "receipt_key_required")
          end
        end

        entries = build_entries(model, column_names, rows, config)
        database_index, readback_errors = fetch_database_rows(model, connection, config, entries)

        entries.map do |entry|
          matches = database_index[entry[:canonical_key]] || []
          build_receipt(entry, matches, error, readback_errors[entry[:canonical_key]])
        end
      end

      private

      def build_entries(model, column_names, rows, config)
        columns = Array(column_names).map(&:to_s)
        key_indexes = config.key_columns.map { |column| columns.index(column) }
        types = config.key_columns.map { |column| model.type_for_attribute(column) }

        Array(rows).each_with_index.map do |row, position|
          values = key_indexes.map { |index| row[index] }
          cast_values = values.each_with_index.map { |value, index| cast_value(types[index], value) }
          canonical_key = cast_values.each_with_index.map do |value, index|
            canonical_value(types[index], value, source: true)
          end

          {
            position: position,
            source_row: row,
            query_tuple: cast_values,
            canonical_key: canonical_key
          }
        end
      end

      def fetch_database_rows(model, connection, config, entries)
        index = Hash.new { |hash, key| hash[key] = [] }
        errors = {}
        unique_entries = entries.uniq { |entry| entry[:canonical_key] }

        unique_entries.each_slice(config.group_size) do |chunk|
          begin
            rows = execute_key_query(model, connection, config, chunk)
            rows.each do |row|
              key = config.key_columns.each_with_index.map do |column, index|
                canonical_value(model.type_for_attribute(column), row[index + 1], source: false)
              end
              number = row[0]
              row_hash = { "receipt_number" => number }
              config.key_columns.each_with_index { |column, index| row_hash[column] = row[index + 1] }
              index[key] << { number: number, row: row_hash }
            end
          rescue StandardError => error
            chunk.each { |entry| errors[entry[:canonical_key]] = error }
          end
        end

        [index, errors]
      end

      def execute_key_query(model, connection, config, chunk)
        key_list = config.key_columns.map { |column| connection.quote_column_name(column) }.join(", ")
        tuple_list = chunk.map do |entry|
          "(" + entry[:query_tuple].map { |value| connection.quote(value) }.join(", ") + ")"
        end.join(", ")
        number_column = config.number_column.presence || "id"

        sql = <<~SQL.squish
          SELECT #{connection.quote_column_name(number_column)} AS receipt_number,
                 #{key_list}
          FROM #{model.quoted_table_name}
          WHERE (#{key_list}) IN (#{tuple_list})
        SQL

        connection.select_rows(sql, "ActiveRecord Import Receipts")
      end

      def build_receipt(entry, matches, import_error, readback_error)
        if matches.size == 1
            match = matches.first
            Receipt.new(
              position: entry[:position],
              status: Receipt::CONFIRMED,
              id: match[:number],
              number: match[:number],
              row: match[:row],
              source: entry[:source_row]
            )
        elsif matches.size > 1
          Receipt.new(
            position: entry[:position],
            status: Receipt::AMBIGUOUS,
            reason: "multiple_database_rows_match_receipt_key",
            source: entry[:source_row]
          )
        elsif import_error
          Receipt.new(
            position: entry[:position],
            status: Receipt::FAILED,
            reason: "import_failed: #{import_error.class}: #{import_error.message}",
            source: entry[:source_row]
          )
        elsif readback_error
          Receipt.new(
            position: entry[:position],
            status: Receipt::UNCONFIRMED,
            reason: "receipt_readback_failed: #{readback_error.class}: #{readback_error.message}",
            source: entry[:source_row]
          )
        else
          Receipt.new(
            position: entry[:position],
            status: Receipt::UNCONFIRMED,
            reason: "receipt_key_not_found_after_import",
            source: entry[:source_row]
          )
        end
      end

      def cast_value(type, value)
        return value if value.nil? || type.nil?
        type.cast(value)
      rescue StandardError
        value
      end

      def canonical_value(type, value, source:)
        value = source ? cast_value(type, value) : deserialize_value(type, value)
        return nil if value.nil?

        case value
        when true then "true"
        when false then "false"
        when Time, DateTime, ActiveSupport::TimeWithZone
          value.respond_to?(:utc) ? value.utc.strftime("%Y-%m-%d %H:%M:%S.%6N") : value.to_s
        when Date then value.iso8601
        when BigDecimal then value.to_s("F")
        else value.to_s
        end
      end

      def deserialize_value(type, value)
        return value if value.nil? || type.nil?
        type.deserialize(value)
      rescue StandardError
        value
      end
    end
  end
end

class ActiveRecord::Base
  class << self
    # Imports rows and returns an +ActiveRecord::Import::Result+ whose +receipts+
    # are ordered by the original source position. Unlike +import+, a database
    # error is collected on the receipts/result so callers can reconcile the
    # rows that were and were not committed.
    def import_receipts(*args)
      options = args.last.is_a?(::Hash) ? args.pop.dup : {}
      configured = options[:receipts]
      options[:receipts] =
        if configured.is_a?(::Hash)
          configured.merge(collect_errors: true)
        else
          { collect_errors: true }
        end

      bulk_import(*args, options)
    end

    alias_method :import_with_receipts, :import_receipts
    alias_method :import_receipt, :import_receipts
  end
end
