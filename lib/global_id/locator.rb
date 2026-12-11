# frozen_string_literal: true
require 'active_support/core_ext/enumerable' # For Enumerable#index_by

class GlobalID
  module Locator
    class InvalidModelIdError < StandardError; end
    class Error < StandardError; end

    # Raised by GlobalID::Locator.fetch when the GlobalID is valid but the
    # record it references no longer exists. The record is gone for good, so
    # retrying won't help.
    class RecordNotFound < Error; end

    # Raised by GlobalID::Locator.fetch when the record couldn't be located
    # due to any other error in the backend, such as a database connection
    # error. The record may still exist, so retrying may succeed.
    class RecordUnavailable < Error; end

    # One position in a multi-app batch resolution. The status is the
    # reconciled result for that exact input position; repeated Global IDs
    # share the same resolved record without creating extra backend reads.
    class BatchEntry
      attr_reader :index, :input, :gid, :app, :model_name, :model_id,
                  :status, :record, :error

      def initialize(index:, input: nil, gid: nil, status: :pending,
                     record: nil, error: nil)
        @index = index
        @input = input
        @gid = gid
        @app = gid&.app&.to_s&.downcase
        @model_name = gid&.model_name
        @model_id = gid&.model_id
        @status = status
        @record = record
        @error = error
      end

      def update!(status:, record: nil, error: nil)
        @status = status
        @record = record
        @error = error
        self
      end

      def copy_state_from(entry)
        @status = entry.status
        @record = entry.record
        @error = entry.error
        self
      end

      def found?; @status == :found; end
      def missing?; @status == :missing; end
      def unknown?; %i[unknown unavailable].include?(@status); end
      def unavailable?; unknown?; end
      def invalid?; @status == :invalid; end
      def disallowed?; @status == :disallowed; end
      def pending?; @status == :pending; end
      def successful?; found?; end

      def [](key)
        case key.to_s
        when 'index' then @index
        when 'input' then @input
        when 'gid' then @gid
        when 'app', 'source', 'app_name' then @app
        when 'model_name' then @model_name
        when 'model_id' then @model_id
        when 'status', 'state' then @status
        when 'record', 'object' then @record
        when 'error' then @error
        when 'found' then found?
        when 'missing' then missing?
        when 'unknown', 'unavailable' then unknown?
        when 'invalid' then invalid?
        when 'disallowed' then disallowed?
        end
      end

      def to_h
        {
          index: @index,
          input: @input,
          gid: @gid&.to_s,
          app: @app,
          model_name: @model_name,
          model_id: @model_id,
          status: @status,
          record: @record,
          error: @error&.message
        }
      end

      def inspect
        "#<#{self.class.name} index=#{@index.inspect} app=#{@app.inspect} status=#{@status.inspect}>"
      end
    end

    # An ordered array of {BatchEntry} objects with convenience groups for
    # each reconciliation state. It remains an Array so existing enumeration
    # and position-based code can consume it directly.
    class BatchReport < Array
      def initialize(entries = [])
        super(entries)
      end

      def entries; self; end
      def statuses; map(&:status); end
      def found_entries; select(&:found?); end
      def missing_entries; select(&:missing?); end
      def unknown_entries; select(&:unknown?); end
      def invalid_entries; select(&:invalid?); end
      def disallowed_entries; select(&:disallowed?); end

      def records; found_entries.map(&:record); end
      alias found_records records

      def by_app
        each_with_object({}) do |entry, grouped|
          app = entry.app || :unknown
          grouped[app] ||= []
          grouped[app] << entry
        end
      end

      def summary
        {
          found: found_entries.size,
          missing: missing_entries.size,
          unknown: unknown_entries.size,
          invalid: invalid_entries.size,
          disallowed: disallowed_entries.size
        }
      end

      def [](key)
        if key.is_a?(Symbol) || key.is_a?(String)
          case key.to_sym
          when :found then found_entries
          when :missing then missing_entries
          when :unknown, :unavailable then unknown_entries
          when :invalid then invalid_entries
          when :disallowed then disallowed_entries
          when :records, :found_records then records
          when :results, :entries then self
          when :summary then summary
          when :by_app then by_app
          else super(key)
          end
        else
          super
        end
      end

      def retry_unknown!(options = {})
        GlobalID::Locator.retry_unknown(self, options)
      end
    end

    BatchResult = BatchReport
    BatchItem = BatchEntry

    class << self
      # The default locator used when no app-specific locator is found.
      attr_accessor :default_locator

      # Takes either a GlobalID or a string that can be turned into a GlobalID
      #
      # Options:
      # * <tt>:includes</tt> - A Symbol, Array, Hash or combination of them.
      #   The same structure you would pass into a +includes+ method of Active Record.
      #   If present, locate will load all the relationships specified here.
      #   See https://guides.rubyonrails.org/active_record_querying.html#eager-loading-associations.
      # * <tt>:only</tt> - A class, module or Array of classes and/or modules that are
      #   allowed to be located.  Passing one or more classes limits instances of returned
      #   classes to those classes or their subclasses.  Passing one or more modules in limits
      #   instances of returned classes to those including that module.  If no classes or
      #   modules match, +nil+ is returned.
      def locate(gid, options = {})
        gid = GlobalID.parse(gid)

        return unless gid && find_allowed?(gid, options[:only])

        locator = locator_for(gid)

        if locator.method(:locate).arity == 1
          GlobalID.deprecator.warn "It seems your locator is defining the `locate` method only with one argument. Please make sure your locator is receiving the options argument as well, like `locate(gid, options = {})`."
          locator.locate(gid)
        else
          locator.locate(gid, options.except(:only))
        end
      end

      # Like .locate, but instead of returning +nil+ or leaking the backend's
      # own exceptions when the record can't be returned, it raises one of two
      # GlobalID-specific errors so callers can tell the cases apart:
      #
      # * GlobalID::Locator::RecordNotFound when the record no longer exists.
      #   Retrying won't help.
      # * GlobalID::Locator::RecordUnavailable when the record couldn't be
      #   located due to any other failure in the backend, like a database
      #   connection error. The record may still exist, so retrying may succeed.
      #
      # The distinction is drawn without knowing the backend's exception
      # classes: the record is looked up through a query that doesn't raise on
      # missing records (like .locate_many's +:ignore_missing+), so an empty
      # result means the record is gone, while an error from the query itself
      # means the backend is unavailable.
      #
      # Returns +nil+ for a blank or unparseable GlobalID, or one disallowed by
      # the +:only+ option, just like .locate, and accepts the same options.
      #
      # Note: custom locators registered with .use need to implement locate_many
      # with support for the +:ignore_missing+ option for this method to work.
      def fetch(gid, options = {})
        gid = GlobalID.parse(gid)

        return unless gid && find_allowed?(gid, options[:only])

        fetch_record(gid, options.except(:only)) or raise RecordNotFound, "Couldn't find record for #{gid}"
      end

      # Resolves a batch that may contain Global IDs from more than one app.
      #
      # Unlike {locate_many}, this method never lets one app's backend failure
      # turn entries from another app into missing records. Every input
      # position gets a {BatchEntry} with one of these statuses:
      #
      # * +:found+ - the app/locator returned the record.
      # * +:missing+ - the batch query succeeded and the record was absent.
      # * +:unknown+ - the source directory or its locator failed; the record
      #   may still exist and the batch can be rechecked after recovery.
      # * +:invalid+ - the input could not be parsed as a Global ID.
      # * +:disallowed+ - the +:only+ restriction excluded the GID.
      #
      # GIDs are grouped by their normalized app before reaching a locator, so
      # an app never receives GIDs generated by another application even when
      # both use the same model name and numeric id. Repeated exact GIDs are
      # looked up once per app group while still producing one entry per input
      # position.
      def locate_many_with_status(gids, options = {})
        options = options.dup
        entries = build_batch_entries(gids, options)
        resolve_batch_entries(entries, options)
        BatchReport.new(entries)
      end
      alias_method :locate_many_with_results, :locate_many_with_status
      alias_method :resolve_many, :locate_many_with_status
      alias_method :locate_batch, :locate_many_with_status
      alias_method :batch_locate, :locate_many_with_status

      # Rechecks only the +:unknown+ entries in a {BatchReport}. Found,
      # missing, invalid and disallowed positions are left untouched. This is
      # the recovery path for an independently unavailable app/directory.
      def retry_unknown(report, options = {})
        entries = Array(report).select do |entry|
          entry.is_a?(BatchEntry) && entry.unknown?
        end
        return report if entries.empty?

        resolve_batch_entries(entries, options.dup.merge(retry_unknown: true))
        report
      end
      alias_method :recheck_unknown, :retry_unknown
      alias_method :refresh_unknown, :retry_unknown

      # Takes an array of GlobalIDs or strings that can be turned into a GlobalIDs.
      # GIDs from one app continue to use that app's locator in one efficient
      # locate_many call. Mixed-app lists are grouped by app and reconciled in
      # their original order.
      #
      # By default the GlobalIDs will be located using Model.find(array_of_ids), so the
      # models must respond to that finder signature.
      #
      # This approach will efficiently call only one #find (or #where(id: id), when using ignore_missing)
      # per model class, but still interpolate the results to match the order in which the gids were passed.
      #
      # Options:
      # * <tt>:includes</tt> - A Symbol, Array, Hash or combination of them
      #   The same structure you would pass into a includes method of Active Record.
      #   @see https://guides.rubyonrails.org/active_record_querying.html#eager-loading-associations
      #   If present, locate_many will load all the relationships specified here.
      #   Note: It only works if all the gids models have that relationships.
      # * <tt>:only</tt> - A class, module or Array of classes and/or modules that are
      #   allowed to be located.  Passing one or more classes limits instances of returned
      #   classes to those classes or their subclasses.  Passing one or more modules in limits
      #   instances of returned classes to those including that module.  If no classes or
      #   modules match, +nil+ is returned.
      # * <tt>:ignore_missing</tt> - By default, locate_many will call #find on the model to locate the
      #   ids extracted from the GIDs. In Active Record (and other data stores following the same pattern),
      #   #find will raise an exception if a named ID can't be found. When you set this option to true,
      #   we will use #where(id: ids) instead, which does not raise on missing records.
      # * <tt>:batch_size</tt> - When passed to the default BaseLocator, each model's ids are split
      #   into batches of at most this many ids, bounding query size and keeping round trips tied to
      #   model groups and batches rather than the total list size.
      def locate_many(gids, options = {})
        if (allowed_gids = parse_allowed(gids, options[:only])).any?
          if same_app?(allowed_gids)
            locator = locator_for(allowed_gids.first)
            locator.locate_many(allowed_gids, options)
          else
            locate_many_across_apps(allowed_gids, options)
          end
        else
          []
        end
      end

      # Takes either a SignedGlobalID or a string that can be turned into a SignedGlobalID
      #
      # Options:
      # * <tt>:includes</tt> - A Symbol, Array, Hash or combination of them
      #   The same structure you would pass into a includes method of Active Record.
      #   @see https://guides.rubyonrails.org/active_record_querying.html#eager-loading-associations
      #   If present, locate_signed will load all the relationships specified here.
      # * <tt>:only</tt> - A class, module or Array of classes and/or modules that are
      #   allowed to be located.  Passing one or more classes limits instances of returned
      #   classes to those classes or their subclasses.  Passing one or more modules in limits
      #   instances of returned classes to those including that module.  If no classes or
      #   modules match, +nil+ is returned.
      def locate_signed(sgid, options = {})
        SignedGlobalID.find sgid, options
      end

      # Takes an array of SignedGlobalIDs or strings that can be turned into a SignedGlobalIDs.
      # The SignedGlobalIDs are located using Model.find(array_of_ids), so the models must respond to
      # that finder signature.
      #
      # This approach will efficiently call only one #find per model class, but still interpolate
      # the results to match the order in which the gids were passed.
      #
      # Options:
      # * <tt>:includes</tt> - A Symbol, Array, Hash or combination of them
      #   The same structure you would pass into a includes method of Active Record.
      #   @see https://guides.rubyonrails.org/active_record_querying.html#eager-loading-associations
      #   If present, locate_many_signed will load all the relationships specified here.
      #   Note: It only works if all the gids models have that relationships.
      # * <tt>:only</tt> - A class, module or Array of classes and/or modules that are
      #   allowed to be located.  Passing one or more classes limits instances of returned
      #   classes to those classes or their subclasses.  Passing one or more modules in limits
      #   instances of returned classes to those including that module.  If no classes or
      #   modules match, +nil+ is returned.
      def locate_many_signed(sgids, options = {})
        locate_many sgids.collect { |sgid| SignedGlobalID.parse(sgid, options.slice(:for)) }.compact, options
      end

      # Tie a locator to an app.
      # Useful when different apps collaborate and reference each others' Global IDs.
      #
      # The locator can be either a block or a class.
      #
      # Using a block:
      #
      #   GlobalID::Locator.use :foo do |gid, options|
      #     FooRemote.const_get(gid.model_name).find(gid.model_id)
      #   end
      #
      # Using a class:
      #
      #   GlobalID::Locator.use :bar, BarLocator.new
      #
      #   class BarLocator
      #     def locate(gid, options = {})
      #       @search_client.search name: gid.model_name, id: gid.model_id
      #     end
      #   end
      def use(app, locator = nil, &locator_block)
        raise ArgumentError, 'No locator provided. Pass a block or an object that responds to #locate.' unless locator || block_given?

        URI::GID.validate_app(app)

        @locators[normalize_app(app)] = locator || BlockLocator.new(locator_block)
      end

      def locator_for(gid)
        @locators.fetch(normalize_app(gid.app)) { default_locator }
      end

      private
        def find_allowed?(gid, only = nil)
          only ? Array(only).any? { |c| gid.model_class <= c } : true
        end

        def fetch_record(gid, options)
          locator_for(gid).locate_many([gid], options.merge(ignore_missing: true)).first
        rescue => error
          raise RecordUnavailable, "Couldn't fetch record for #{gid}: #{error.message}"
        end

        def parse_allowed(gids, only = nil)
          gids.collect { |gid| GlobalID.parse(gid) }.compact.select { |gid| find_allowed?(gid, only) }
        end

        def normalize_app(app)
          app.to_s.downcase
        end

        def same_app?(gids)
          gids.map { |gid| normalize_app(gid.app) }.uniq.length == 1
        end

        def locate_many_across_apps(allowed_gids, options)
          entries = allowed_gids.map.with_index do |gid, index|
            BatchEntry.new(index: index, input: gid, gid: gid, status: :pending)
          end

          entries.group_by { |entry| normalize_app(entry.app) }.each_value do |group|
            locator = locator_for(group.first.gid)
            results = locator.locate_many(group.map(&:gid), options)
            reconcile_entries!(group, results)
          end

          entries.filter_map { |entry| entry.record }
        end

        def build_batch_entries(gids, options)
          Array(gids).each_with_index.map do |input, index|
            gid, parse_error = parse_batch_gid(input)

            if gid.nil?
              error = parse_error || ArgumentError.new("Invalid Global ID: #{input.inspect}")
              BatchEntry.new(index: index, input: input, status: :invalid, error: error)
            elsif options[:only] && !allowed_batch_gid?(gid, options[:only])
              BatchEntry.new(index: index, input: input, gid: gid, status: :disallowed)
            else
              BatchEntry.new(index: index, input: input, gid: gid, status: :pending)
            end
          end
        end

        def parse_batch_gid(input)
          return [input, nil] if input.is_a?(GlobalID)

          [GlobalID.parse(input), nil]
        rescue StandardError => error
          [nil, error]
        end

        def allowed_batch_gid?(gid, only)
          find_allowed?(gid, only)
        rescue StandardError
          false
        end

        def resolve_batch_entries(entries, options)
          retry_unknown = options[:retry_unknown]
          resolvable = entries.select do |entry|
            entry.gid && (entry.status == :pending || (retry_unknown && entry.unknown?))
          end

          resolvable.group_by { |entry| normalize_app(entry.app) }.each do |_app, group|
            resolve_app_group(group, options.except(:only, :retry_unknown))
          end
        end

        def resolve_app_group(entries, options)
          # Exact duplicate GIDs are one backend lookup; their original
          # positions are reconciled to the same BatchEntry state below.
          unique_gids = entries.map(&:gid).uniq
          lookup_entries = unique_gids.map do |gid|
            BatchEntry.new(index: nil, gid: gid, status: :pending)
          end
          locator = locator_for(unique_gids.first)
          batch_options = options.merge(ignore_missing: true)

          begin
            results = locator.locate_many(unique_gids, batch_options)
            reconcile_entries!(lookup_entries, results)
          rescue StandardError => batch_error
            lookup_entries.each do |entry|
              resolve_entry_with_fetch!(entry, options, batch_error)
            end
          end

          lookup_by_gid = lookup_entries.each_with_object({}) do |entry, grouped|
            grouped[entry.gid] = entry
          end

          entries.each do |entry|
            source = lookup_by_gid[entry.gid]
            entry.copy_state_from(source) if source
          end
        end

        def reconcile_entries!(entries, results)
          result_array = Array(results)

          if result_array.length == entries.length
            entries.each_with_index do |entry, index|
              assign_reconciled_record(entry, result_array[index])
            end
            return
          end

          results_by_key = {}
          result_array.each do |record|
            key = result_identity_key(record)
            results_by_key[key] ||= record
          end

          entries.each do |entry|
            record = entry_identity_keys(entry).filter_map { |key| results_by_key[key] }.first
            assign_reconciled_record(entry, record)
          end
        end

        def assign_reconciled_record(entry, record)
          if record.nil?
            entry.update!(status: :missing)
          else
            entry.update!(status: :found, record: record)
          end
        end

        def result_identity_key(record)
          identifier = record.respond_to?(:id) ? record.id : record
          [:record, record.class.name, normalize_batch_identifier(identifier)]
        end

        def entry_identity_keys(entry)
          id_key = normalize_batch_identifier(entry.model_id)
          keys = [[:record, entry.model_name.to_s, id_key]]

          begin
            model_class = entry.gid.model_class
            keys << [:record, model_class.name.to_s, id_key] if model_class.respond_to?(:name)
          rescue StandardError
            # The URI model name is still sufficient for ordinary locators.
          end

          keys
        end

        def normalize_batch_identifier(identifier)
          Array(identifier).flatten.map { |part| part.to_s }.join('/')
        end

        def resolve_entry_with_fetch!(entry, options, _batch_error)
          record = fetch(entry.gid, options.except(:only))
          entry.update!(status: :found, record: record)
        rescue RecordNotFound => error
          entry.update!(status: :missing, error: error)
        rescue StandardError => error
          entry.update!(status: :unknown, error: error)
        end
    end

    private
      @locators = {}

      class BaseLocator
        def model_class(gid)
          gid.model_name.constantize
        end

        def locate(gid, options = {})
          return unless model_id_is_valid?(gid)
          model_class = gid.model_class
          model_class = model_class.includes(options[:includes]) if options[:includes]

          model_class.find gid.model_id
        end

        def locate_many(gids, options = {})
          ids_by_model = Hash.new { |hash, key| hash[key] = [] }

          gids.each do |gid|
            next unless model_id_is_valid?(gid)
            ids_by_model[gid.model_class] << gid.model_id
          end

          records_by_model_and_id = {}

          ids_by_model.each do |model, ids|
            ids = ids.uniq { |id| Array(id).map(&:to_s).join('/') }
            records = find_records(
              model,
              ids,
              ignore_missing: options[:ignore_missing],
              includes: options[:includes],
              batch_size: options[:batch_size]
            )

            records_by_id = records.index_by do |record|
              record.id.is_a?(Array) ? record.id.map(&:to_s) : record.id.to_s
            end

            records_by_model_and_id[model] = records_by_id
          end

          gids.filter_map { |gid| records_by_model_and_id.dig(gid.model_class, gid.model_id) }
        end

        private
          def find_records(model_class, ids, options)
            model_class = model_class.includes(options[:includes]) if options[:includes]
            return [] if ids.empty?

            batch_size = options[:batch_size]
            id_batches = batch_size ? ids.each_slice(batch_size).to_a : [ids]

            id_batches.flat_map do |batch|
              if options[:ignore_missing] && model_class.respond_to?(:where)
                model_class.where(primary_key(model_class) => batch)
              else
                model_class.find(batch)
              end
            end
          end

          def model_id_is_valid?(gid)
            Array(gid.model_id).size == Array(primary_key(gid.model_class)).size
          end

          def primary_key(model_class)
            model_class.respond_to?(:primary_key) ? model_class.primary_key : :id
          end
      end

      class UnscopedLocator < BaseLocator
        def locate(gid, options = {})
          unscoped(gid.model_class) { super }
        end

        private
          def find_records(model_class, ids, options)
            unscoped(model_class) { super }
          end

          def unscoped(model_class)
            if model_class.respond_to?(:unscoped)
              model_class.unscoped { yield }
            else
              yield
            end
          end
      end

      self.default_locator = UnscopedLocator.new

      class BlockLocator
        def initialize(block)
          @locator = block
        end

        def model_class(gid)
          gid.model_name.constantize
        end

        def locate(gid, options = {})
          @locator.call(gid, options)
        end

        def locate_many(gids, options = {})
          gids.map { |gid| locate(gid, options) }
        end
      end
  end
end
