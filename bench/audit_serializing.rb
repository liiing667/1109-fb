# frozen_string_literal: true

$LOAD_PATH.unshift(File.join(File.dirname(__FILE__), '..', 'lib'))
require 'grape-entity'
require 'benchmark'

class AuditBenchEntity < Grape::Entity
  expose :id
  expose :name
  expose :payload
end

rows = Array.new(20_000) do |index|
  { id: index, name: "row-#{index}", payload: "value-#{index}" }
end

iterations = 10

def measure(iterations, &block)
  Benchmark.realtime do
    iterations.times(&block)
  end
end

normal = measure(iterations) do
  AuditBenchEntity.represent(rows, serializable: true)
end

audited = measure(iterations) do
  AuditBenchEntity.represent_with_audit(rows, serializable: true)
end

puts format('normal: %.4fs', normal)
puts format('audited: %.4fs', audited)
puts format('audited/normal: %.2fx', audited / normal)
