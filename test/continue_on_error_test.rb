# frozen_string_literal: true

require File.expand_path("#{File.dirname(__FILE__)}/test_helper")

# The animals table has a unique index on name (uk_animals) that no validation
# covers, so a duplicate name passes validations and is rejected by the database
# itself. The topics table has a NOT NULL title column.
describe "#import with :continue_on_error" do
  let(:columns) { %w(name size) }

  def animal_names
    Animal.order(:name).pluck(:name)
  end

  context "when no row conflicts" do
    it "commits every row and reports no failures" do
      result = Animal.import columns, [["Dog", "big"], ["Cat", "small"]], continue_on_error: true

      assert_equal [], result.failed_instances
      assert_equal %w(Cat Dog), animal_names
    end
  end

  context "when a row conflicts with a row that is already committed" do
    it "reports the rejected row and commits the rest" do
      Animal.create!(name: "Cat", size: "original")

      result = Animal.import columns, [["Dog", "big"], ["Cat", "changed"], ["Bird", "tiny"]], continue_on_error: true

      assert_equal ["Cat"], result.failed_instances.map(&:name)
      assert_equal %w(Bird Cat Dog), animal_names
      assert_equal "original", Animal.find_by(name: "Cat").size
    end

    it "builds a failed instance from the rejected row when importing values" do
      Animal.create!(name: "Cat", size: "original")

      result = Animal.import columns, [["Cat", "changed"]], continue_on_error: true

      assert_equal 1, result.failed_instances.size
      failed = result.failed_instances.first
      assert_kind_of Animal, failed
      assert_equal "Cat", failed.name
      assert_equal "changed", failed.size
      assert_equal "original", Animal.find_by(name: "Cat").size
    end

    it "reports the conflicting models themselves when importing models" do
      Animal.create!(name: "Cat")

      dog = Animal.new(name: "Dog")
      cat = Animal.new(name: "Cat")
      bird = Animal.new(name: "Bird")

      result = Animal.import [dog, cat, bird], continue_on_error: true

      assert_equal [cat], result.failed_instances
      assert_equal %w(Bird Cat Dog), animal_names
    end

    it "reports rows rejected by a not-null constraint" do
      values = [["Valid", "Jerry"], [nil, "No Title"], ["Also Valid", "Chad"]]
      result = Topic.import %w(title author_name), values, validate: false, continue_on_error: true

      assert_equal 1, result.failed_instances.size
      assert_nil result.failed_instances.first.title
      assert_equal ["Valid", "Also Valid"], Topic.order(:id).pluck(:title)
    end

    it "reports duplicates within the import itself" do
      result = Animal.import columns, [["Panda", nil], ["Panda", nil], ["Koala", nil]], continue_on_error: true

      assert_equal ["Panda"], result.failed_instances.map(&:name)
      assert_equal %w(Koala Panda), animal_names
    end
  end

  context "with batches" do
    it "continues with the remaining batches after a conflict" do
      Animal.create!(name: "C3")

      values = [["R1", nil], ["R2", nil], ["C3", "changed"], ["R4", nil], ["R5", nil]]
      result = Animal.import columns, values, batch_size: 2, continue_on_error: true

      assert_equal ["C3"], result.failed_instances.map(&:name)
      assert_equal %w(C3 R1 R2 R4 R5), animal_names
      assert_nil Animal.find_by(name: "C3").size
    end

    it "keeps batching when a large import has a sparse conflict" do
      Animal.create!(name: "R050")

      values = (1..100).map { |i| ["R#{i.to_s.rjust(3, '0')}", nil] }
      sql = capture_insert_sql do
        @result = Animal.import columns, values, batch_size: 100, continue_on_error: true
      end

      assert_equal ["R050"], @result.failed_instances.map(&:name)
      assert_equal 100, Animal.count
      assert_operator sql.size, :<, 50, "expected the conflict to be isolated without falling back to one insert per row"
      assert_operator @result.num_inserts, :<, 50
    end
  end

  context "when validation failures and database failures mix" do
    let(:validated_animal) do
      Class.new(Animal) do
        validates :size, presence: true

        def self.name
          "ValidatedAnimal"
        end

        # the animals table has no type column for STI to populate
        def self.finder_needs_type_condition?
          false
        end
      end
    end

    it "reports both, each against its own entry" do
      Animal.create!(name: "Cat", size: "original")

      values = [["Dog", nil], ["Cat", "changed"], ["Bird", "tiny"]]
      result = validated_animal.import columns, values, continue_on_error: true

      assert_equal %w(Dog Cat), result.failed_instances.map(&:name)
      assert_equal %w(Bird Cat), animal_names
      assert_equal "original", Animal.find_by(name: "Cat").size
    end

    it "keeps dataset indexes aligned with :track_validation_failures" do
      Animal.create!(name: "Cat", size: "original")

      values = [["Dog", nil], ["Cat", "changed"], ["Bird", "tiny"]]
      result = validated_animal.import columns, values, continue_on_error: true, track_validation_failures: true

      assert_equal [0, 1], result.failed_instances.map(&:first)
      assert_equal %w(Dog Cat), result.failed_instances.map { |_, instance| instance.name }
    end
  end

  context "with :track_validation_failures" do
    it "tracks the dataset index of database failures" do
      Animal.create!(name: "Cat")

      values = [["Dog", "big"], ["Cat", "changed"], ["Bird", "tiny"]]
      result = Animal.import columns, values, continue_on_error: true, track_validation_failures: true

      index, instance = result.failed_instances.first
      assert_equal 1, index
      assert_equal "Cat", instance.name
    end
  end

  context "when retried with the same data" do
    it "reports the previously committed rows as this run's conflicts" do
      values = [["Dog", "big"], ["Cat", "small"], ["Bird", "tiny"]]

      first = Animal.import columns, values, continue_on_error: true
      assert_equal [], first.failed_instances
      assert_equal 3, Animal.count

      retry_result = Animal.import columns, values, continue_on_error: true
      assert_equal %w(Dog Cat Bird), retry_result.failed_instances.map(&:name)
      assert_equal 3, Animal.count
    end

    it "reports the rows a previous partial import committed as conflicts, and only those" do
      Animal.create!(name: "Cat", size: "original")
      values = [["Dog", "big"], ["Cat", "changed"], ["Bird", "tiny"]]

      first = Animal.import columns, values, continue_on_error: true
      assert_equal ["Cat"], first.failed_instances.map(&:name)

      retry_result = Animal.import columns, values, continue_on_error: true
      assert_equal %w(Bird Cat Dog), retry_result.failed_instances.map(&:name).sort
      assert_equal 3, Animal.count
      assert_equal "original", Animal.find_by(name: "Cat").size
    end
  end

  context "with :all_or_none" do
    let(:topic_columns) { %w(title author_name) }
    let(:mixed_values) { [["LDAP", "Jerry Carter"], ["No Author", ""]] }

    it "imports nothing when a record fails validation" do
      assert_no_difference "Topic.count" do
        result = Topic.import topic_columns, mixed_values, all_or_none: true
        assert_equal 1, result.failed_instances.size
      end
    end

    it "imports nothing when a record fails validation, even with :continue_on_error" do
      assert_no_difference "Topic.count" do
        result = Topic.import topic_columns, mixed_values, all_or_none: true, continue_on_error: true
        assert_equal 1, result.failed_instances.size
      end
    end
  end

  context "without :continue_on_error" do
    it "raises the database error by default" do
      Animal.create!(name: "Cat")

      Animal.transaction(requires_new: true) do
        assert_raise(ActiveRecord::StatementInvalid) do
          Animal.import columns, [["Dog", nil], ["Cat", nil]]
        end
      end
      assert_equal ["Cat"], animal_names
    end
  end
end

# Run outside the transactional test wrapper so the committed and unattempted
# rows of a failed import can be checked against the real database, and so the
# recovery path without a surrounding transaction is exercised.
describe "#import when the database rejects a row mid-import" do
  self.use_transactional_tests = false

  setup { Animal.delete_all }
  teardown { Animal.delete_all }

  it "raises by default, leaving committed batches in place and later batches unattempted" do
    Animal.create!(name: "C3")

    values = [["R1", nil], ["R2", nil], ["C3", "changed"], ["R4", nil], ["R5", nil]]
    assert_raise(ActiveRecord::StatementInvalid) do
      Animal.import %w(name size), values, batch_size: 2
    end

    assert_equal %w(C3 R1 R2), Animal.order(:id).pluck(:name)
    assert_nil Animal.find_by(name: "C3").size
  end

  it "leaves no transaction open and does not hold up unrelated imports" do
    Animal.create!(name: "C2")

    assert_raise(ActiveRecord::StatementInvalid) do
      Animal.import %w(name), [["R1"], ["C2"]]
    end

    assert_not Animal.connection.transaction_open?
    assert_difference "Animal.count", +1 do
      Animal.import %w(name), [["R4"]]
    end
  end

  it "commits and reports per row with :continue_on_error, leaving no transaction open" do
    Animal.create!(name: "C2")

    result = Animal.import %w(name), [["R1"], ["C2"], ["R3"]], continue_on_error: true

    assert_equal ["C2"], result.failed_instances.map(&:name)
    assert_equal %w(C2 R1 R3), Animal.order(:id).pluck(:name)
    assert_not Animal.connection.transaction_open?
  end
end
