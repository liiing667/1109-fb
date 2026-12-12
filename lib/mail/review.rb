# encoding: utf-8
# frozen_string_literal: true

require 'json'
require 'uri'

module Mail
  # A small, client-neutral review model for contract-review style mail flows.
  #
  # The ordinary Mail API is excellent for parsing and constructing MIME
  # messages, but a review surface has a few additional needs:
  #
  # * one stable tree of bodies, alternatives, attachments and inline resources;
  # * language-aware fallback for translated parts that share a short name;
  # * a deterministic navigation from a selected plain body to a nested
  #   alternative and its embedded signature document;
  # * metadata-only access for large attachments;
  # * item-by-item reconciliation after export and re-import.
  #
  # `Mail::Review.build(mail, locale: 'zh-CN')` returns a plain Hash-like
  # Manifest that can be serialized to JSON and consumed by either a mobile or
  # web client. The core manifest is independent of the requesting client.
  module Review
    FORMAT = 'mail.review-manifest/1'
    RECONCILIATION_FORMAT = 'mail.review-reconciliation/1'

    SIGNATURE_HINT = /(?:application\/(?:pgp|pkcs7)-signature|signature|signing|signed|contract-sign|签署|签名|签章)/i
    SIGNATURE_DELIMITER = /\A--[ \t]*\z/
    LANGUAGE_TAG = /\A[a-z]{2,3}(?:-[a-z0-9]{2,8})*\z/i

    class Error < StandardError; end

    class Manifest < Hash
      def initialize(data = {})
        super()
        merge!(data)
      end

      def items
        self[:items] ||= []
      end

      def selected_body
        self[:selected_body]
      end

      def attachments
        self[:attachments] || []
      end

      def inline_resources
        self[:inline_resources] || []
      end

      def bodies
        self[:bodies] || []
      end

      def navigation
        self[:navigation] || {}
      end

      def find_item(key)
        items.find { |item| item[:key] == key || item[:id] == key }
      end

      def to_json(*args)
        JSON.generate(to_h, *args)
      end
    end

    module Language
      extend self

      def normalize_tag(tag)
        tag.to_s.strip.downcase.tr('_', '-').gsub(/\s+/, '-')
      end

      def primary_tag(tag)
        normalize_tag(tag).split('-').first
      end

      # Accepts a BCP-47 tag, an Accept-Language header value, or an array
      # of either. Region and primary-language fallbacks are expanded while
      # preserving the caller's quality ordering as far as practical.
      def preferences(locale)
        raw_values = Array(locale).flat_map { |value| value.to_s.split(',') }
        preferences = []

        raw_values.each do |entry|
          tag, quality = entry.split(';', 2)
          tag = normalize_tag(tag)
          next if tag.empty?

          quality_value = quality.to_s[/q=([0-9.]+)/, 1]
          weight = quality_value ? quality_value.to_f : 1.0
          preferences << [tag, weight]

          parts = tag.split('-')
          if parts.size > 1
            preferences << [parts.first, weight * 0.9]
            if parts.first.match?(/\A[a-z]{2}\z/) && parts[1]&.match?(/\A[A-Za-z]{2}\z/)
              preferences << ["#{parts.first}-#{parts[1].downcase}", weight * 0.95]
            end
          end
        end

        preferences.sort_by { |_, weight| -weight }.map(&:first).uniq
      end

      # Lower score is a better match. +nil+ means that no preference was
      # supplied and document order should decide.
      def score(tags, preferences)
        return nil if preferences.empty?

        normalized_tags = Array(tags).map { |tag| normalize_tag(tag) }.reject(&:empty?)
        return 9_000 if normalized_tags.empty?

        best = 10_000
        normalized_tags.each do |tag|
          preferences.each_with_index do |preferred, index|
            rank = index * 10
            if tag == preferred
              best = [best, rank].min
            elsif primary_tag(tag) == primary_tag(preferred)
              best = [best, rank + 1].min
            end
          end
        end
        best
      end

      def matched?(tags, preferences)
        score = score(tags, preferences)
        !score.nil? && score < 9_000
      end
    end

    module References
      extend self

      def extract(text, base_location = nil)
        return [] if text.nil?

        references = []
        seen = {}
        scan_attributes(text) do |target|
          add(references, seen, target, base_location)
        end
        scan_cids(text) do |cid|
          add(references, seen, "cid:#{cid}", base_location)
        end
        references
      end

      def scan_attributes(text)
        text.to_s.scan(/(?:src|href|xlink:href)\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s>]+))/i) do |match|
          yield Array(match).compact.first.to_s
        end
      end

      def scan_cids(text)
        text.to_s.scan(/\bcid:([^\s"'>\)\]]+)/i) do |match|
          yield Array(match).first.to_s
        end
      end

      def add(references, seen, raw_target, base_location)
        target = raw_target.to_s.strip
        return if target.empty?
        return if target.start_with?('#')
        return if target =~ /\A(?:mailto|tel|data|javascript):/i

        resolved = resolve(target, base_location)
        key = [kind(target), target, resolved].join("\0")
        return if seen[key]

        seen[key] = true
        references << { kind: kind(target), target: target, resolved: resolved }
      end

      def kind(target)
        return :cid if target.start_with?('cid:')
        return :uri if target =~ /\A[a-z][a-z0-9+.-]*:/i
        :relative
      end

      def resolve(target, base_location)
        return target if target.start_with?('cid:')
        return target unless base_location && !base_location.to_s.empty?

        base = URI.parse(base_location)
        return target unless base.absolute?

        URI.join(base, target).to_s
      rescue URI::Error
        target
      end
    end

    module Signature
      extend self

      # Extracts the conventional "-- " signature separator and the notes that
      # follow it. Keeping the exact trailing text lets a reconciliation check
      # whether export/import changed the explanation below a signature.
      def footer(text)
        return nil if text.nil?

        lines = text.to_s.split(/\r?\n/)
        index = lines.index { |line| line =~ SIGNATURE_DELIMITER }
        return nil unless index

        after = lines[(index + 1)..] || []
        non_empty = after.reject { |line| line.strip.empty? }
        footer_lines = non_empty.reject do |line|
          line =~ /\A(?:--+|_{3,}|Sent from(?: my)?|发自我的|从我的(?:iPhone|Android|手机|设备)发送)/i
        end

        {
          delimiter: lines[index].rstrip,
          delimiter_line: index + 1,
          signature_lines: after.map(&:rstrip),
          footer_note: footer_lines.join("\n").strip,
          exact_after_separator: after.join("\n").strip
        }
      end
    end

    class Node
      attr_reader :mail, :parent, :index, :depth, :id

      def initialize(mail, parent = nil, index = nil)
        @mail = mail
        @parent = parent
        @index = index
        @depth = parent ? parent.depth + 1 : 0
        @id = parent ? "#{parent.id}/#{index}" : 'root'
        @children = nil
      end

      def path
        @parent ? @parent.path + [@index] : []
      end

      def header_field(name)
        return nil unless mail.respond_to?(:header) && mail.header
        mail.header[name]
      rescue StandardError
        nil
      end

      def header_text(name)
        field = header_field(name)
        return nil if field.nil?

        Array(field).map do |value|
          text = value.respond_to?(:decoded) ? value.decoded : value.to_s
          text.to_s.strip
        end.reject(&:empty?).join(', ')
      rescue StandardError
        nil
      end

      def media_type
        type = mail.respond_to?(:mime_type) ? mail.mime_type : nil
        type.to_s.downcase.strip
      end

      def main_type
        media_type.split('/').first.to_s
      end

      def sub_type
        media_type.split('/', 2).last.to_s
      end

      def rfc822?
        media_type == 'message/rfc822'
      end

      def multipart?
        media_type.start_with?('multipart/') ||
          (mail.respond_to?(:multipart?) && mail.multipart?)
      end

      def container?
        multipart? || rfc822?
      end

      def children
        return [] unless container?
        return @children if @children

        if rfc822?
          parsed = Mail.new(mail.decoded)
          @children = [Node.new(parsed, self, 0)]
        else
          @children = Array(mail.parts).each_with_index.map do |part, index|
            Node.new(part, self, index)
          end
        end
      rescue StandardError
        @children = []
      end

      def disposition
        field = header_field(:content_disposition)
        if field.respond_to?(:disposition_type)
          field.disposition_type.to_s.downcase
        else
          header_text('content-disposition').to_s.split(';').first.to_s.downcase
        end
      end

      def filename
        name = mail.respond_to?(:filename) ? mail.filename : nil
        name.to_s.strip.empty? ? nil : name.to_s
      rescue StandardError
        nil
      end

      def content_id
        value = header_text('content-id')
        return nil if value.nil?
        value.gsub(/\A<|>\z/, '')
      end

      def content_location
        header_text('content-location')
      end

      def content_description
        header_text('content-description')
      end

      def charset
        mail.respond_to?(:charset) ? mail.charset : nil
      end

      def languages
        tags = header_text('content-language').to_s.split(',').flat_map do |part|
          part.strip.split(/\s+/)
        end.map { |tag| Language.normalize_tag(tag) }.reject(&:empty?)

        content_type = mail.respond_to?(:content_type) ? mail.content_type : nil
        parameters = content_type.respond_to?(:parameters) ? content_type.parameters : {}
        language_parameter = parameters['language'] || parameters[:language]
        if language_parameter
          tags.concat(Array(language_parameter).flat_map { |value| value.to_s.split(',') }
                     .map { |tag| Language.normalize_tag(tag) }.reject(&:empty?))
        end
        tags.uniq
      end

      def raw_size
        body = mail.respond_to?(:body) ? mail.body : nil
        source = body.respond_to?(:raw_source) ? body.raw_source : nil
        source.respond_to?(:bytesize) ? source.bytesize : source.to_s.bytesize
      rescue StandardError
        0
      end

      def textual?
        return true if media_type.start_with?('text/')
        # RFC 2045 defaults a MIME entity without Content-Type to text/plain.
        # Keep legacy/non-MIME messages reviewable instead of treating their
        # only body as an unknown resource.
        media_type.empty? && !container? && !mail_attachment?
      end

      def mail_attachment?
        mail.respond_to?(:attachment?) && mail.attachment?
      rescue StandardError
        false
      end

      def inline_resource?
        disposition == 'inline' || !content_id.nil? || !content_location.nil?
      end

      def attachment?
        disposition == 'attachment' || (mail_attachment? && !inline_resource?)
      end

      def kind
        return :container if container?
        return :attachment if attachment?
        return :inline_resource if inline_resource?
        return :body if textual?
        :resource
      end

      def signature_hint?
        haystack = [media_type, filename, content_description, content_location].compact.join(' ')
        haystack =~ SIGNATURE_HINT ? true : false
      end

      def stable_ref
        return "cid:#{content_id}" if content_id
        return "location:#{content_location}" if content_location
        return "name:#{filename}" if filename
        nil
      end

      # Decodes only textual MIME parts. Binary attachments are never read by
      # the manifest builder; clients can call #read_text or the underlying
      # Mail::Part when the user actually opens a preview.
      def read_text
        return nil unless textual?

        decoded = mail.body.decoded
        charset_value = charset
        if charset_value && !charset_value.to_s.strip.empty?
          decoded = Mail::Encodings.transcode_charset(decoded, charset_value, 'UTF-8')
        end
        decoded.to_s
      end

      def read_binary
        mail.respond_to?(:decoded) ? mail.decoded : mail.body.decoded
      end

      def descriptor(include_text: true)
        hash = {
          id: id,
          path: path,
          depth: depth,
          key: nil,
          stable_identity: nil,
          kind: kind,
          role: signature_hint? ? :signature_document : nil,
          media_type: media_type,
          main_type: main_type,
          sub_type: sub_type,
          charset: charset,
          languages: languages,
          language: languages.first,
          filename: filename,
          disposition: disposition,
          content_id: content_id,
          content_location: content_location,
          content_description: content_description,
          raw_size: raw_size,
          attachment: kind == :attachment,
          inline_resource: kind == :inline_resource,
          signature_hint: signature_hint?
        }

        if include_text && textual?
          hash[:text] = read_text
          hash[:references] = References.extract(hash[:text], content_location)
        else
          hash[:references] = []
        end
        hash
      end
    end

    class Builder
      DEFAULT_OPTIONS = {
        client: 'web',
        include_text: true,
        selected_key: nil,
        selected_id: nil,
        locale: nil
      }.freeze

      def initialize(source, options = {})
        @source = source
        @message = source.is_a?(Mail::Message) ? source : Mail.new(source.to_s)
        @options = DEFAULT_OPTIONS.merge(options)
        @locale = @options[:locale] || @options[:language]
        @preferences = Language.preferences(@locale)
        @nodes = []
        @entries = []
        @descriptors = []
        @keys_by_node = {}
      end

      def build
        root = Node.new(@message)
        visit(root)
        @entries = @nodes.map { |node| [node, node.descriptor(include_text: @options[:include_text])] }
        assign_keys
        @descriptors = @entries.map(&:last)
        index_descriptors

        body_nodes = @nodes.select { |node| node.textual? && !node.container? }
        selected_node = select_body(body_nodes)
        selected = descriptor_for(selected_node)
        if selected
          selected[:selection] = selection_metadata(selected_node)
          selected[:signature_footer] = Signature.footer(selected[:text])
        end

        navigation = build_navigation(selected_node)
        resources = build_resource_index
        link_references(resources)

        Manifest.new(
          format: FORMAT,
          client: @options[:client],
          locale: @locale&.to_s,
          language_preferences: @preferences,
          message: message_summary,
          selected_body: selected,
          bodies: @descriptors.select { |item| !item[:text].nil? },
          items: @descriptors,
          attachments: @descriptors.select { |item| item[:kind] == :attachment },
          inline_resources: @descriptors.select { |item| item[:kind] == :inline_resource },
          resources: resources.values.uniq,
          navigation: navigation,
          signature_footer: selected ? selected[:signature_footer] : nil,
          counts: {
            nodes: @nodes.size,
            bodies: @descriptors.count { |item| !item[:text].nil? },
            attachments: @descriptors.count { |item| item[:kind] == :attachment },
            inline_resources: @descriptors.count { |item| item[:kind] == :inline_resource },
            containers: @descriptors.count { |item| item[:kind] == :container }
          }
        )
      end

      private

      def visit(node)
        @nodes << node
        node.children.each { |child| visit(child) }
      end

      def assign_keys
        counts = Hash.new(0)
        @entries.each do |node, descriptor|
          base = node.stable_ref || "#{descriptor[:kind]}:#{descriptor[:id]}"
          occurrence = counts[base] += 1
          key = occurrence == 1 ? base : "#{base}##{occurrence}"
          descriptor[:key] = key
          descriptor[:stable_identity] = base
          @keys_by_node[node.object_id] = key
        end
      end

      def index_descriptors
        @descriptor_by_key = @descriptors.each_with_object({}) { |item, hash| hash[item[:key]] = item }
        @descriptor_by_id = @descriptors.each_with_object({}) { |item, hash| hash[item[:id]] = item }
      end

      def descriptor_for(node)
        return nil unless node
        @entries.find { |candidate, _| candidate.object_id == node.object_id }&.last
      end

      def key_for(node)
        @keys_by_node[node.object_id]
      end

      def select_body(nodes)
        return nil if nodes.empty?

        if @options[:selected_key]
          return nodes.find { |node| key_for(node) == @options[:selected_key] } ||
                 @nodes.find { |node| key_for(node) == @options[:selected_key] }
        end
        if @options[:selected_id]
          return nodes.find { |node| node.id == @options[:selected_id] }
        end

        plain = nodes.select { |node| node.media_type == 'text/plain' }
        pool = plain.empty? ? nodes : plain

        ranked = pool.each_with_index.map do |node, index|
          [Language.score(node.languages, @preferences), index, node]
        end
        best_score = ranked.map { |score, _, _| score }.compact.min
        chosen = if best_score.nil?
          ranked.last&.last
        else
          ranked.select { |score, _, _| score == best_score }.min_by { |_, index, _| index }&.last
        end
        chosen || pool.first
      end

      def selection_metadata(node)
        score = Language.score(node.languages, @preferences)
        {
          strategy: node.media_type == 'text/plain' ? :plain_text : :only_text_representation,
          language_score: score,
          language_matched: Language.matched?(node.languages, @preferences),
          fallback_reason:
            if @preferences.empty?
              :no_locale_preference
            elsif node.languages.empty?
              :language_neutral_part
            elsif !Language.matched?(node.languages, @preferences)
              :no_matching_language
            end
        }
      end

      def alternative_ancestor(node)
        current = node.parent
        while current
          return current if current.media_type == 'multipart/alternative'
          current = current.parent
        end
        nil
      end

      def child_on_path(container, node)
        current = node
        while current.parent && current.parent.object_id != container.object_id
          current = current.parent
        end
        current
      end

      def build_navigation(selected)
        return {} unless selected

        container = alternative_ancestor(selected)
        next_alternative = nil
        if container
          path_child = child_on_path(container, selected)
          siblings = container.children
          current_index = siblings.index { |node| node.object_id == path_child.object_id } ||
                          siblings.index { |node| node.object_id == selected.object_id }
          next_alternative = siblings[(current_index + 1)..].to_a.find do |node|
            node.container? || node.textual?
          end
        end

        signature_scope = next_alternative || container || @root
        signature = find_signature_document(signature_scope) || find_signature_document(@root)

        {
          selected_key: key_for(selected),
          selected_id: selected.id,
          alternative_container_key: container ? key_for(container) : nil,
          alternative_container_id: container ? container.id : nil,
          next_alternative_key: next_alternative ? key_for(next_alternative) : nil,
          next_alternative_id: next_alternative ? next_alternative.id : nil,
          signature_document_key: signature ? key_for(signature) : nil,
          signature_document_id: signature ? signature.id : nil,
          jump: signature ? 'selected_body -> next_alternative -> signature_document' : nil,
          chain: chain_ids(selected)
        }
      end

      def chain_ids(node)
        chain = []
        current = node
        while current
          chain << { id: current.id, key: key_for(current), media_type: current.media_type }
          current = current.parent
        end
        chain.reverse
      end

      def descendants(node, accumulator = [])
        accumulator << node
        node.children.each { |child| descendants(child, accumulator) }
        accumulator
      end

      def signature_score(node)
        score = 0
        score += 100 if node.media_type =~ %r{application/(?:pgp|pkcs7)-signature}i
        score += 80 if node.filename.to_s =~ SIGNATURE_HINT
        score += 40 if node.content_description.to_s =~ SIGNATURE_HINT
        score += 20 if node.inline_resource?
        score += 10 if node.media_type == 'application/pdf' && node.filename.to_s =~ /contract|sign|签署|签名/i
        score.zero? ? nil : score
      end

      def find_signature_document(scope)
        candidates = descendants(scope).map { |node| [signature_score(node), node] }.compact
        best = candidates.max_by { |score, _| score }
        best&.last
      end

      def build_resource_index
        resources = {}
        @nodes.each do |node|
          descriptor = descriptor_for(node)
          next unless descriptor

          entry = nil
          if node.content_id
            ref = "cid:#{node.content_id}"
            entry ||= resource_entry(descriptor, ref)
            entry[:aliases] << ref
            resources[ref] = entry
          end
          if node.content_location
            ref = node.content_location
            entry ||= resource_entry(descriptor, ref)
            entry[:aliases] << ref
            resources[ref] = entry
          end
        end
        resources
      end

      def resource_entry(descriptor, reference)
        {
          reference: reference,
          aliases: [reference],
          key: descriptor[:key],
          id: descriptor[:id],
          kind: descriptor[:kind],
          media_type: descriptor[:media_type],
          filename: descriptor[:filename],
          content_id: descriptor[:content_id],
          content_location: descriptor[:content_location],
          referenced_by: [],
          reused: false
        }
      end

      def link_references(resources)
        @descriptors.each do |descriptor|
          Array(descriptor[:references]).each do |reference|
            target = reference[:resolved] || reference[:target]
            resource = resources[target]
            resource ||= resources.values.find do |entry|
              entry[:reference] == reference[:target] ||
                entry[:content_id] && "cid:#{entry[:content_id]}" == reference[:target] ||
                entry[:content_location] == reference[:target]
            end
            next unless resource

            reference[:resource_key] = resource[:key]
            resource[:referenced_by] << descriptor[:key]
            resource[:referenced_by].uniq!
            resource[:reused] = resource[:referenced_by].size > 1
          end
        end
      end

      def message_summary
        message = @message
        {
          message_id: message.message_id.to_s,
          subject: message.subject.to_s,
          from: Array(message.from).map(&:to_s),
          to: Array(message.to).map(&:to_s),
          cc: Array(message.cc).map(&:to_s),
          date: message.header[:date]&.value.to_s,
          mime_version: message.header[:mime_version]&.value.to_s,
          multipart: message.multipart?
        }
      rescue StandardError
        {}
      end
    end

    class Reconciler
      ITEM_FIELDS = %i[
        id path kind role media_type charset languages language filename
        disposition content_id content_location content_description signature_hint
      ].freeze

      BODY_FIELDS = %i[key id media_type language languages text].freeze

      def initialize(before, after)
        @before = before
        @after = after
      end

      def compare
        before_index = index(@before)
        after_index = index(@after)

        matched = []
        missing = []
        added = []
        changed = []

        before_index.each do |key, before_item|
          after_item = after_index[key]
          if after_item.nil?
            missing << summary(before_item)
            next
          end

          differences = compare_items(before_item, after_item)
          matched << { key: key, id: before_item[:id], equal: differences.empty?, differences: differences }
          differences.each { |difference| changed << difference.merge(key: key) }
        end

        after_index.each do |key, after_item|
          added << summary(after_item) unless before_index.key?(key)
        end

        body_report = compare_bodies
        footer_report = compare_footers
        equal = added.empty? && missing.empty? && changed.empty? &&
                body_report[:equal] && footer_report[:equal]

        {
          format: RECONCILIATION_FORMAT,
          equal: equal,
          matched_count: matched.size,
          added: added,
          missing: missing,
          changed: changed,
          matched: matched,
          selected_body: body_report,
          signature_footer: footer_report
        }
      end

      private

      def index(manifest)
        Array(manifest && manifest[:items]).each_with_object({}) do |item, hash|
          hash[item[:key]] = item
        end
      end

      def summary(item)
        item.slice(:key, :id, :kind, :media_type, :filename, :content_id, :content_location)
      end

      def compare_items(before, after)
        ITEM_FIELDS.each_with_object([]) do |field, differences|
          next if before[field] == after[field]
          differences << {
            field: field,
            before: before[field],
            after: after[field]
          }
        end
      end

      def compare_bodies
        before = @before && @before[:selected_body]
        after = @after && @after[:selected_body]
        if before.nil? && after.nil?
          return { equal: true, reason: 'no_selected_body' }
        end
        return { equal: false, reason: 'selected_body_missing' } if before.nil? || after.nil?

        differences = BODY_FIELDS.each_with_object([]) do |field, result|
          result << { field: field, before: before[field], after: after[field] } if before[field] != after[field]
        end
        {
          equal: differences.empty?,
          before_key: before[:key],
          after_key: after[:key],
          differences: differences
        }
      end

      def compare_footers
        before = @before && @before[:signature_footer]
        after = @after && @after[:signature_footer]
        if before.nil? && after.nil?
          return { equal: true, reason: 'no_signature_footer' }
        end
        return { equal: false, reason: 'signature_footer_missing' } if before.nil? || after.nil?

        fields = %i[delimiter_line footer_note exact_after_separator]
        differences = fields.each_with_object([]) do |field, result|
          result << { field: field, before: before[field], after: after[field] } if before[field] != after[field]
        end
        { equal: differences.empty?, differences: differences }
      end
    end

    def self.build(source, options = {})
      Builder.new(source, options).build
    end

    def self.reconcile(before, after)
      Reconciler.new(before, after).compare
    end
  end

  class Message
    def review(options = {})
      Mail::Review.build(self, options)
    end
  end
end
