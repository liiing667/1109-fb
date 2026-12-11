# frozen_string_literal: true

require 'spec_helper'
require 'dentaku'

describe Dentaku::Calculator, 'evaluation trace' do
  let(:calculator) { described_class.new }

  describe 'result and trace plumbing' do
    it 'returns the same value as a normal strict evaluation' do
      expression = 'IF(amount > 100, amount * rate, base)'
      data = { amount: 150, rate: 0.1, base: 5 }

      expect(calculator.evaluate_with_trace(expression, data).value)
        .to eq(calculator.evaluate!(expression, data))
    end

    it 'exposes the rule text alongside the trace' do
      expression = '1 + 2'
      result = calculator.evaluate_with_trace(expression)

      expect(result.value).to eq(3)
      expect(result.trace.expression).to eq(expression)
      expect(result.trace).not_to be_empty
    end

    it 'does not change ordinary untraced evaluation' do
      expect(calculator.evaluate!('a + b', a: 1, b: 2)).to eq(3)
    end
  end

  describe 'identifier reads' do
    it 'records the value actually used for each identifier read' do
      result = calculator.evaluate_with_trace('a + b', a: 2, b: 3)

      reads = result.reads.map { |event| [event.name, event.value] }
      expect(reads).to eq([['a', 2], ['b', 3]])
    end

    it 'distinguishes an external variable from a same-named inner binding' do
      # outer `x` is the collection; inner `x` is each element
      expression = 'SUM(MAP(x, x, x * 2))'
      result = calculator.evaluate_with_trace(expression, x: [1, 2])

      expect(result.value).to eq(6)

      outer = result.trace.reads_for('x').select { |e| e.details[:source] == :external }
      inner = result.trace.reads_for('x').select { |e| e.details[:source] == :binding }

      expect(outer.map(&:value)).to eq([[1, 2]])
      expect(inner.map(&:value)).to eq([1, 2])
      expect(inner.map { |e| e.details[:scope] }).to all(be_positive)
      expect(outer.map { |e| e.details[:scope] }).to all(eq(0))
    end

    it 'records repeated reads separately rather than only the last value' do
      result = calculator.evaluate_with_trace('a + a + a', a: 4)

      expect(result.trace.reads_for('a').size).to eq(3)
      expect(result.trace.value_of('a')).to eq(4)
    end

    it 'records a stored formula read as a formula source with the resolved value' do
      calculator.store_formula(:doubled, 'a * 2')
      result = calculator.evaluate_with_trace('doubled + 1', a: 5)

      read = result.trace.reads_for('doubled').first
      expect(read.details[:source]).to eq(:formula)
      expect(read.value).to eq(10)
      expect(result.value).to eq(11)
    end

    it 'records the value produced by a lazily supplied proc' do
      result = calculator.evaluate_with_trace('a + 1', a: -> { 7 })

      read = result.trace.reads_for('a').first
      expect(read.details[:source]).to eq(:proc)
      expect(read.value).to eq(7)
    end
  end

  describe 'short circuiting' do
    it 'records the taken IF branch and marks the other branch skipped without evaluating it' do
      calls = { count: 0 }
      calculator.add_function(:boom, :numeric, ->(x) { calls[:count] += 1; x })

      result = calculator.evaluate_with_trace('IF(flag, 1, boom(99))', flag: true)

      expect(result.value).to eq(1)
      expect(calls[:count]).to eq(0)

      branch = result.branches.find { |e| e.details[:construct] == :if }
      expect(branch.details[:choice]).to eq(:then)
      expect(branch.details[:predicate_value]).to eq(true)

      skipped = result.skipped.find { |e| e.details[:construct] == :if }
      expect(skipped.details[:branch]).to eq(:else)
      expect(skipped.details[:reason]).to eq(:short_circuit)

      decision = result.trace.decisions.first
      expect(decision[:construct]).to eq(:if)
      expect(decision[:choice]).to eq(:then)
      expect(result.trace.data_used).to include(['flag', true])
    end

    it 'does not list an unevaluated short-circuited identifier as evidence' do
      # the "paid" input lives only in the branch that never runs
      result = calculator.evaluate_with_trace('IF(flag, base, paid)', flag: true, base: 10, paid: 999)

      expect(result.value).to eq(10)
      expect(result.trace.reads_for('paid')).to be_empty
      expect(result.skipped.map { |e| e.details[:node] }).to include(an_instance_of(String))
    end

    it 'records an AND right operand as skipped when the left side is decisive' do
      calls = { count: 0 }
      calculator.add_function(:boom, :numeric, ->(x) { calls[:count] += 1; x })

      result = calculator.evaluate_with_trace('1 > 2 AND boom(1) > 0')

      expect(result.value).to eq(false)
      expect(calls[:count]).to eq(0)

      skipped = result.skipped.find { |e| e.details[:reason] == :short_circuit }
      expect(skipped.details[:branch]).to eq(:right)
    end

    it 'records an OR right operand as skipped when the left side decides' do
      result = calculator.evaluate_with_trace('1 < 2 OR missing')

      expect(result.value).to eq(true)
      skipped = result.skipped.find { |e| e.details[:reason] == :short_circuit }
      expect(skipped.details[:branch]).to eq(:right)
      expect(result.trace.reads_for('missing')).to be_empty
    end
  end

  describe 'CASE tiers' do
    let(:rule) do
      'CASE tier WHEN 1 THEN fee * 1 WHEN 2 THEN fee * 2 ELSE fee * 3 END'
    end

    it 'records the switch value, the evaluated whens and the matched tier' do
      result = calculator.evaluate_with_trace(rule, tier: 2, fee: 10)

      expect(result.value).to eq(20)

      switch = result.branches.find { |e| e.details[:choice] == :switch }
      expect(switch.details[:switch_value]).to eq(2)

      whens = result.branches.select { |e| e.details[:choice] == :when }
      expect(whens.map { |e| e.details[:matched] }).to eq([false, true])

      taken = result.branches.find { |e| e.details[:choice] == :then }
      expect(taken).not_to be_nil

      decision = result.trace.decisions.find { |d| d[:construct] == :case && d[:choice] == :then }
      expect(decision[:switch_value]).to eq(2)
      expect(result.trace.data_used.map(&:first)).to include('tier', 'fee')

      # the else branch and the tier-1 result were never evaluated
      skipped_nodes = result.skipped.map { |e| e.details[:branch] }
      expect(skipped_nodes).to include(:then, :else)
    end

    it 'only evaluates the when clauses up to and including the match' do
      calls = { count: 0 }
      calculator.add_function(:probe, :numeric, ->(x) { calls[:count] += 1; x })
      expression = 'CASE probe(tier) WHEN 1 THEN 1 WHEN 2 THEN 2 ELSE 3 END'

      result = calculator.evaluate_with_trace(expression, tier: 1)

      expect(result.value).to eq(1)
      # probe runs once for the switch; whens compare literals only
      expect(calls[:count]).to eq(1)
      expect(result.skipped.map { |e| e.details[:branch] }).to include(:then, :else)
    end

    it 'records the else branch when no when matches' do
      result = calculator.evaluate_with_trace(rule, tier: 9, fee: 10)

      expect(result.value).to eq(30)
      expect(result.branches.map { |e| e.details[:choice] }).to include(:else)
    end
  end

  describe 'missing parameters' do
    it 'raises an UnboundVariableError carrying the partial trace' do
      expect {
        calculator.evaluate_with_trace('a + b', a: 1)
      }.to raise_error(Dentaku::UnboundVariableError) { |error|
        expect(error.unbound_variables).to eq(['b'])
        expect(error.trace).to be_a(Dentaku::Trace)
        expect(error.trace.reads_for('a').map(&:value)).to eq([1])
      }
    end

    it 'the permissive trace returns nil and keeps the failure evidence' do
      result = calculator.trace('a + b', a: 1)

      expect(result.value).to be_nil
      error_event = result.trace.to_a.find { |e| e[:type] == :error }
      expect(error_event[:unbound]).to eq(['b'])
    end

    it 'still evaluates a branch whose own variables are all present' do
      result = calculator.evaluate_with_trace('IF(flag, a, b)', flag: true, a: 5)
      expect(result.value).to eq(5)
    end
  end

  describe 'numeric anomalies' do
    it 'traces division by zero and attaches the trace to the raised error' do
      expect {
        calculator.evaluate_with_trace('1 / 0')
      }.to raise_error(Dentaku::ZeroDivisionError) { |error|
        expect(error.trace).to be_a(Dentaku::Trace)
        expect(error.trace.to_a.last[:type]).to eq(:error)
      }
    end

    it 'permissive trace records a non-finite overflow instead of leaking Infinity' do
      result = calculator.trace('10 ^ (10 ^ 6)')

      expect(result.value).to be_nil
      expect(result.trace.to_a.last[:type]).to eq(:error)
    end
  end

  describe 'expression reuse' do
    it 'reuses a cached AST across evaluations but keeps independent traces' do
      calculator.enable_ast_cache
      node = calculator.ast('a + 1')

      first = calculator.evaluate_with_trace(node, a: 1)
      second = calculator.evaluate_with_trace(node, a: 2)

      expect(first.value).to eq(2)
      expect(second.value).to eq(3)
      expect(first.trace).not_to equal(second.trace)
      expect(first.trace.value_of('a')).to eq(1)
      expect(second.trace.value_of('a')).to eq(2)
    end

    it 'evaluates the same expression twice with different taken branches' do
      expression = 'IF(flag, a, b)'
      on = calculator.evaluate_with_trace(expression, flag: true, a: 1, b: 2)
      off = calculator.evaluate_with_trace(expression, flag: false, a: 1, b: 2)

      expect(on.branches.first.details[:choice]).to eq(:then)
      expect(off.branches.first.details[:choice]).to eq(:else)
    end
  end

  describe 'side effects and laziness stay in scope' do
    it 'evaluates a volatile predicate exactly once during a traced evaluation' do
      calls = { count: 0 }
      calculator.add_function(:vol, :numeric, ->(x) { calls[:count] += 1; x }, volatile: true)

      calculator.evaluate_with_trace('IF(vol(2) > 1, a, b)', a: 1, b: 2)

      expect(calls[:count]).to eq(1)
    end

    it 'never invokes a function inside a skipped branch' do
      calls = { count: 0 }
      calculator.add_function(:boom, :numeric, ->(x) { calls[:count] += 1; x })

      calculator.evaluate_with_trace('IF(1 > 2, boom(1), 0)')
      calculator.evaluate_with_trace('CASE 1 WHEN 1 THEN 0 ELSE boom(2) END')

      expect(calls[:count]).to eq(0)
    end

    it 'keeps enum inner side effects bounded to the real elements' do
      seen = []
      calculator.add_function(:watch, :numeric, ->(x) { seen << x; x })

      result = calculator.evaluate_with_trace('MAP(nums, x, watch(x))', nums: [1, 2])

      expect(result.value).to eq([1, 2])
      expect(seen).to eq([1, 2])
    end
  end

  describe 'evidence minimality' do
    it 'records one read per actual identifier evaluation, not a full static tree dump' do
      result = calculator.evaluate_with_trace('IF(flag, a, b)', flag: true, a: 1, b: 2)

      # only `flag` and `a` were read; `b` belongs to the skipped branch
      expect(result.reads.map(&:name)).to eq(%w(flag a))
      expect(result.trace.reads_for('b')).to be_empty
    end

    it 'returns plain serializable event hashes' do
      result = calculator.evaluate_with_trace('a + 1', a: 1)

      hashes = result.to_h[:trace]
      expect(hashes).to all(include(:sequence, :type, :scope))
      expect(hashes.first[:name]).to eq('a')
    end
  end
end
