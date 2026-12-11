# frozen_string_literal: true

$LOAD_PATH.unshift(File.join(File.dirname(__FILE__), '..', 'lib'))
require 'grape-entity'
require 'date'
require 'json'

class AuditSmokeItem < Grape::Entity
  expose :name
  expose(
    :value,
    fallback: Grape::Entity::Audit::Cached.new('cached', source: :cache, updated_at: Date.new(2024, 3, 1))
  ) do |object, _options|
    raise 'source unavailable' if object[:value].nil?

    object[:value]
  end
end

class AuditSmokeCollection < Grape::Entity
  expose :items, using: AuditSmokeItem
end

payload = {
  items: [
    { name: 'first', value: nil },
    { name: 'second', value: 'fresh' }
  ]
}

response = AuditSmokeCollection.represent_with_audit(payload)

expected_data = {
  items: [
    { name: 'first', value: 'cached' },
    { name: 'second', value: 'fresh' }
  ]
}

abort "unexpected data: #{response.data.inspect}" unless response.data == expected_data
abort "expected one fallback, got #{response.diagnostics.size}" unless response.diagnostics.size == 1

diagnostic = response.diagnostics.first
abort "unexpected path: #{diagnostic.path.inspect}" unless diagnostic.path == [:items, 0, :value]
abort 'fallback was not marked' unless diagnostic.fallback?
abort "unexpected date: #{diagnostic.updated_at.inspect}" unless diagnostic.updated_at == Date.new(2024, 3, 1)

error_child = Class.new(Grape::Entity) do
  expose(:name) { |object, _options| object[:name] }
  expose(:value) do |object, _options|
    raise 'missing' if object[:value].nil?

    object[:value]
  end
end

error_parent = Class.new(Grape::Entity) do
  expose :items, using: error_child
end

error_response = error_parent.represent_with_audit(
  { items: [{ name: 'first', value: nil }, { name: 'second', value: 'fresh' }] }
)

abort "unexpected partial data: #{error_response.data.inspect}" unless error_response.data == {
  items: [
    { name: 'first' },
    { name: 'second' }
  ]
}
abort 'expected one error' unless error_response.errors.size == 1
abort "unexpected error path: #{error_response.errors.first.path.inspect}" unless
  error_response.errors.first.path == [:items, 0, :value]

puts JSON.pretty_generate(
  data: response.data,
  diagnostics: response.diagnostics.map(&:to_h),
  partial_data: error_response.data,
  errors: error_response.errors.map(&:to_h)
)
