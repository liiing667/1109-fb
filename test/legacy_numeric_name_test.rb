# frozen_string_literal: true

require 'test_helper'

# Compatibility release scenario:
#
#   * legacy rows persist the processing status as integers;
#   * the new public interface introduces string names that themselves look
#     like numbers ("1", "2") mapped onto the same physical integers;
#   * some legacy rows still carry a physical value (99) that is no longer
#     declared by the new enum and must not blow up on read.
#
# A single flattened lookup hash used to let the numeric public name shadow
# the legacy physical value, so writes and subsequent reads resolved to
# different states. These specs pin the read/write namespaces apart.
class LegacyNumericNameTest < Minitest::Spec
  def build_status_attr
    # Numeric-looking public names coexist with legacy physical integers.
    # The public name "2" stringifies to "2", which is also the physical key
    # of the legacy :review state (physical 2). A flattened lookup hash let
    # the new name shadow that legacy state.
    Enumerize::Attribute.new(
      nil,
      :status,
      in: { '1': 1, '2': 20, review: 2 }
    )
  end

  def attr
    @attr ||= build_status_attr
  end

  describe 'namespace separation' do
    it 'resolves a legacy physical integer through the physical namespace' do
      expect(attr.find_value_by_physical_value(1).to_s).must_equal '1'
      expect(attr.find_value_by_physical_value(2).to_s).must_equal 'review'
      expect(attr.find_value_by_physical_value(20).to_s).must_equal '2'
    end

    it 'resolves numeric public names strictly through the name namespace' do
      expect(attr.find_value_by_name('1').value).must_equal 1
      expect(attr.find_value_by_name('2').value).must_equal 20
      expect(attr.find_value_by_name(:review).value).must_equal 2
    end

    it 'keeps a shadowed legacy physical value readable despite the numeric name' do
      # The regression: flattened hash key "2" resolved to the public name,
      # hiding the legacy review state persisted as integer 2.
      expect(attr.find_value_by_name(2).to_s).must_equal '2'
      expect(attr.find_value_by_physical_value(2).to_s).must_equal 'review'
    end

    it 'reads legacy integers back as the same state through the generic reader' do
      expect(attr.find_value(1).to_s).must_equal '1'
      expect(attr.find_value(2).to_s).must_equal 'review'
      expect(attr.find_value(20).to_s).must_equal '2'
    end
  end

  describe 'assignment (form / params) semantics' do
    it 'resolves a numeric string param as the public name' do
      value = attr.find_value_for_assignment('1')
      expect(value.to_s).must_equal '1'
      expect(value.value).must_equal 1
    end

    it 'still accepts the raw legacy integer for back-compat writes' do
      value = attr.find_value_for_assignment(1)
      expect(value.to_s).must_equal '1'
      expect(value.value).must_equal 1
    end

    it 'persists the same physical value whether the name or the integer is used' do
      via_name = attr.find_value_for_assignment('review')
      via_integer = attr.find_value_for_assignment(2)

      expect(via_name.value).must_equal via_integer.value
      expect(via_name.value).must_equal 2
    end

    it 'keeps an integer token on the physical namespace despite a numeric name' do
      # String "2" is the new public name (physical 20); integer 2 is the
      # legacy review code. Type-aware resolution must not collapse them.
      string_name = attr.find_value_for_assignment('2')
      legacy_integer = attr.find_value_for_assignment(2)

      expect(string_name.to_s).must_equal '2'
      expect(string_name.value).must_equal 20
      expect(legacy_integer.to_s).must_equal 'review'
      expect(legacy_integer.value).must_equal 2
    end

    it 'rejects an undeclared status instead of silently coercing it' do
      expect(attr.find_value_for_assignment('99')).must_be_nil
      expect(attr.find_value_for_assignment(:bogus)).must_be_nil
    end

    it 'handles nil safely' do
      expect(attr.find_value(nil)).must_be_nil
      expect(attr.find_value_by_name(nil)).must_be_nil
      expect(attr.find_value_by_physical_value(nil)).must_be_nil
      expect(attr.find_value_for_assignment(nil)).must_be_nil
    end
  end

  describe 'undeclared legacy data' do
    it 'keeps an undeclared physical value readable as nil without raising' do
      expect(attr.find_value_by_physical_value(99)).must_be_nil
      expect(attr.find_value(99)).must_be_nil
    end
  end

  describe 'plain value object with numeric-looking names' do
    before do
      klass = Class.new do
        extend Enumerize
        enumerize :status, in: { '1': 1, '2': 20, review: 2 }
      end
      @klass = klass
    end

    it 'writes the public name and persists the mapped physical value' do
      record = @klass.new
      record.status = '2'
      expect(record.status).must_equal '2'
      expect(record.status.value).must_equal 20
      expect(record.instance_variable_get(:@status)).must_equal 20
    end

    it 'writes the legacy review name and persists its integer' do
      record = @klass.new
      record.status = :review
      expect(record.status).must_equal 'review'
      expect(record.instance_variable_get(:@status)).must_equal 2
    end

    it 'round-trips a shadowed legacy physical value through the reader' do
      record = @klass.new
      record.instance_variable_set(:@status, 2)
      expect(record.status).must_equal 'review'
      expect(record.status.value).must_equal 2
    end

    it 'exposes an undeclared persisted value as nil' do
      record = @klass.new
      record.instance_variable_set(:@status, 99)
      expect(record.status).must_be_nil
    end
  end
end
