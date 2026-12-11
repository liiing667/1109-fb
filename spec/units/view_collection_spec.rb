# frozen_string_literal: true

require 'timeout'
require 'blueprinter/view_collection'

describe 'ViewCollection' do
  subject(:view_collection) { Blueprinter::ViewCollection.new }

  let!(:default_view) { view_collection[:default] }
  let!(:view) { view_collection[:view] }

  let(:default_field) { MockField.new(:default_field) }
  let(:view_field) { MockField.new(:view_field) }
  let(:new_field) { MockField.new(:new_field) }

  let(:default_transformer) { Blueprinter::Transformer.new }

  before do
    default_view << default_field
    view << view_field
  end

  describe '#initialize' do
    it 'should create an identifier, view, and default view' do
      expect(view_collection.views.keys).to eq([:identifier, :default, :view])
    end
  end

  describe '#[]' do
    it 'should return the view if it exists' do
      expect(view_collection.views[:default]).to eq(default_view)
    end

    it 'should create the view if it does not exist' do
      new_view = view_collection[:new_view]
      expect(view_collection.views[:new_view]).to eq(new_view)
    end
  end

  describe '#view?' do
    it 'should return true if the view exists' do
      expect(view_collection.view?(:default)).to eq(true)
    end

    it 'should return false if the view does not exist' do
      expect(view_collection.view?(:missing_view)).to eq(false)
    end
  end

  describe '#inherit' do
    let(:parent_view_collection) { Blueprinter::ViewCollection.new }

    before do
      parent_view_collection[:view] << new_field
    end

    it 'should inherit the fields from the parent view collection' do
      view_collection.inherit(parent_view_collection)
      expect(view.fields).to include(parent_view_collection[:view].fields)
    end
  end

  describe '#fields_for' do
    it 'returns the fields for the view' do
      expect(view_collection.fields_for(:view)).to eq([default_field, view_field])
    end

    it 'returns a frozen array' do
      expect(view_collection.fields_for(:view)).to be_frozen
    end
  end

  describe '#transformers' do
    let(:transformer) { Blueprinter::Transformer.new }

    before do
      view.add_transformer(transformer)
    end

    it 'returns the transformers for the view' do
      expect(view_collection.transformers(:view)).to eq([transformer])
    end

    it 'returns a frozen array' do
      expect(view_collection.transformers(:view)).to be_frozen
    end

    it 'does not return any transformers for another view' do
      view_collection[:foo]
      expect(view_collection.transformers(:foo)).to eq([])
    end

    context 'default view transformer' do
      before do
        default_view.add_transformer(default_transformer)
      end

      it 'should return the transformers for the default view' do
        expect(view_collection.transformers(:default)).to eq([default_transformer])
      end

      it 'should return both the view transformer and default transformers for the view' do
        expect(view_collection.transformers(:view)).to eq([default_transformer, transformer])
      end

      it 'should not alter view transformers of the view on subsequent fetches' do
        view_collection.transformers(:default)
        expect { view_collection.transformers(:default) }
          .not_to change(default_view.view_transformers, :count)
      end
    end

    context 'include view transformer' do
      let!(:includes_view) { view_collection[:includes_view] }
      let!(:nested_view) { view_collection[:nested_view] }

      before do
        includes_view.include_view(:view)
        nested_view.include_view(:includes_view)
      end

      it 'should return the transformers for the included view' do
        expect(view_collection.transformers(:includes_view)).to include(transformer)
      end

      it 'should return the transformers for the nested included view' do
        expect(view_collection.transformers(:nested_view)).to include(transformer)
      end

      it 'should only return unique transformers' do
        includes_view.add_transformer(transformer)
        transformers = view_collection.transformers(:nested_view)
        expect(transformers.uniq.length == transformers.length).to eq(true)
      end

      it 'should return transformers in the correct order' do
        includes_view_transformer = Blueprinter::Transformer.new
        nested_view_transformer = Blueprinter::Transformer.new

        default_view.add_transformer(default_transformer)
        includes_view.add_transformer(includes_view_transformer)
        nested_view.add_transformer(nested_view_transformer)

        expect(view_collection.transformers(:nested_view)).to eq([
          default_transformer, nested_view_transformer, includes_view_transformer, transformer
        ])
      end
    end

    context 'global default transformers' do
      before do
        Blueprinter.configure { |config| config.default_transformers = [default_transformer] }
      end

      context 'with no view transformers' do
        let!(:new_view) { view_collection[:new_view] }

        it 'should return the global default transformers' do
          expect(view_collection.transformers(:new_view)).to include(default_transformer)
        end
      end

      context 'with view transformers' do
        it 'should not return the global default transformers' do
          expect(view_collection.transformers(:view)).to_not include(default_transformer)
        end
      end
    end
  end

  describe 'cache lifecycle' do
    it 'caches fields_for results across calls' do
      first_call = view_collection.fields_for(:view)
      second_call = view_collection.fields_for(:view)

      expect(first_call).to equal(second_call)
    end

    it 'invalidates cache when inherit is called' do
      child = Blueprinter::ViewCollection.new
      child[:default] << default_field

      # Build the cache
      fields_before = child.fields_for(:default)

      # Inherit new fields — cache should be invalidated
      parent = Blueprinter::ViewCollection.new
      parent[:default] << new_field
      child.inherit(parent)

      fields_after = child.fields_for(:default)
      expect(fields_after).not_to equal(fields_before)
      expect(fields_after).to include(new_field)
    end

    it 'child inherits parent fields without mutating the parent' do
      parent = Blueprinter::ViewCollection.new
      parent[:default] << default_field
      parent_fields = parent.fields_for(:default)

      child = Blueprinter::ViewCollection.new
      child.inherit(parent)
      child[:default] << view_field

      # Parent cache is untouched
      expect(parent.fields_for(:default)).to equal(parent_fields)
      expect(parent.fields_for(:default)).not_to include(view_field)

      # Child has both parent and its own fields
      expect(child.fields_for(:default)).to include(default_field)
      expect(child.fields_for(:default)).to include(view_field)
    end

    it 'invalidates cache when a new view is created via []' do
      fields_before = view_collection.fields_for(:view)

      view_collection[:brand_new_view]

      fields_after = view_collection.fields_for(:view)
      expect(fields_after).not_to equal(fields_before)
      expect(fields_after).to eq(fields_before)
    end

    it 'invalidates cache when invalidate_cache! is called after view mutation' do
      # Build the cache by accessing fields
      fields_before = view_collection.fields_for(:view)
      expect(fields_before).to include(default_field, view_field)

      # Mutate the view after cache is built (simulates excludes inside a view block)
      view.exclude_field(:default_field)
      view_collection.invalidate_cache!

      # Cache should rebuild with the exclusion applied
      fields_after = view_collection.fields_for(:view)
      expect(fields_after).not_to include(default_field)
      expect(fields_after).to include(view_field)
    end
  end

  describe 'circular includes' do
    # shared: :a -> :b -> :a (the two declarations that actually form the cycle)
    let(:view_a) { view_collection[:a] }
    let(:view_b) { view_collection[:b] }
    let(:view_c) { view_collection[:c] }

    before do
      view_a << MockField.new(:field_a)
      view_b << MockField.new(:field_b)
      view_c << MockField.new(:field_c)
      view_a.include_view(:b)
      view_b.include_view(:a)
    end

    it 'raises CircularInclude with the full chain when a cyclic view is compiled' do
      expect { view_collection.fields_for(:a) }.to raise_error(
        Blueprinter::Errors::CircularInclude,
        'Circular include_view dependency detected: :a -> :b -> :a'
      )
    end

    it 'names the cycle starting from the view requested for render' do
      expect { view_collection.fields_for(:b) }.to raise_error(
        Blueprinter::Errors::CircularInclude,
        'Circular include_view dependency detected: :b -> :a -> :b'
      )
    end

    it 'raises the same error when reading transformers' do
      expect { view_collection.transformers(:a) }.to raise_error(Blueprinter::Errors::CircularInclude)
    end

    it 'keeps an unrelated view in the same collection renderable' do
      expect { view_collection.fields_for(:a) }.to raise_error(Blueprinter::Errors::CircularInclude)

      expect(view_collection.fields_for(:c).map(&:name)).to eq([:default_field, :view_field, :field_c])
    end

    it 'keeps the default view renderable' do
      expect { view_collection.fields_for(:a) }.to raise_error(Blueprinter::Errors::CircularInclude)

      expect(view_collection.fields_for(:default).map(&:name)).to eq([:default_field])
    end

    it 'recovers after the include that closes the cycle is removed' do
      expect { view_collection.fields_for(:a) }.to raise_error(Blueprinter::Errors::CircularInclude)

      view_b.included_view_names.delete(:a)
      view_collection.invalidate_cache!

      expect(view_collection.fields_for(:a).map(&:name)).to eq([:default_field, :field_a, :field_b])
      expect(view_collection.fields_for(:b).map(&:name)).to eq([:default_field, :field_b])
    end

    it 'detects an indirect cycle introduced through a shared view' do
      view_c.include_view(:a)

      expect { view_collection.fields_for(:c) }.to raise_error(
        Blueprinter::Errors::CircularInclude,
        'Circular include_view dependency detected: :a -> :b -> :a'
      )
    end

    it 'treats a view including itself as a cycle' do
      view_c.include_view(:c)

      expect { view_collection.fields_for(:c) }.to raise_error(
        Blueprinter::Errors::CircularInclude,
        'Circular include_view dependency detected: :c -> :c'
      )
    end

    it 'traverses a wide acyclic inclusion graph without re-expanding shared views per path' do
      # :leaf is shared by :left and :right; :root includes both. Count how often the shared leaf's
      # field set is built while compiling :root. A memoized hit returns a copy instead of re-expanding.
      counted_collection = Class.new(Blueprinter::ViewCollection) do
        attr_reader :leaf_builds

        def initialize
          super
          @leaf_builds = 0
        end

        private

        def build_sortable_fields(view_name)
          @leaf_builds += 1 if view_name == :leaf
          super
        end
      end.new

      leaf = counted_collection[:leaf]
      left = counted_collection[:left]
      right = counted_collection[:right]
      root = counted_collection[:root]
      leaf << MockField.new(:field_leaf)
      left.include_view(:leaf)
      right.include_view(:leaf)
      root.include_view(:left)
      root.include_view(:right)

      expect(counted_collection.fields_for(:root).map(&:name)).to include(:field_leaf)
      expect(counted_collection.leaf_builds).to eq(1)
    end

    it 'keeps memoized field sets independent between the views that share them' do
      acyclic = Blueprinter::ViewCollection.new
      leaf = acyclic[:leaf]
      left = acyclic[:left]
      right = acyclic[:right]
      root = acyclic[:root]
      leaf << MockField.new(:field_leaf)
      left.include_view(:leaf)
      right.include_view(:leaf)
      root.include_view(:left)
      root.include_view(:right)

      expect(acyclic.fields_for(:left).map(&:name)).to include(:field_leaf)
      expect(acyclic.fields_for(:right).map(&:name)).to include(:field_leaf)
      expect(acyclic.fields_for(:root).map(&:name)).to include(:field_leaf)

      # Excluding the shared field on :left applies to :left and views that include it, but not to :right,
      # which includes :leaf through its own branch.
      left.exclude_field(:field_leaf)
      acyclic.invalidate_cache!

      expect(acyclic.fields_for(:left).map(&:name)).not_to include(:field_leaf)
      expect(acyclic.fields_for(:right).map(&:name)).to include(:field_leaf)
      expect(acyclic.fields_for(:root).map(&:name)).not_to include(:field_leaf)
    end

    it 'shares one memoized include traversal across the fields and transformer compilations' do
      acyclic = Blueprinter::ViewCollection.new
      leaf = acyclic[:leaf]
      left = acyclic[:left]
      right = acyclic[:right]
      root = acyclic[:root]
      leaf << MockField.new(:field_leaf)
      left.include_view(:leaf)
      right.include_view(:leaf)
      root.include_view(:left)
      root.include_view(:right)

      acyclic.fields_for(:root)
      acyclic.transformers(:root)

      # Both compilations consult the same per-view traversal memos instead of walking the graph again.
      expect(acyclic.instance_variable_get(:@include_order_cache).keys).to contain_exactly(
        :root, :left, :right, :leaf
      )
      expect(acyclic.instance_variable_get(:@include_order_cache)[:root]).to eq(%i[leaf left right])
    end

    it 'compiles unrelated views concurrently without hanging a worker thread' do
      ready = Queue.new
      threads = 4.times.map do
        Thread.new do
          view_collection.fields_for(:c)
          ready << true
        end
      end

      Timeout.timeout(5) { 4.times { ready.pop } }
      threads.each(&:join)
    end

    it 'raises from every concurrent request for the cyclic view instead of hanging' do
      errors = Timeout.timeout(5) do
        4.times.map do
          Thread.new do
            begin
              view_collection.fields_for(:a)
              nil
            rescue Blueprinter::Errors::CircularInclude
              Blueprinter::Errors::CircularInclude
            end
          end
        end.map(&:value)
      end

      expect(errors).to all(eq(Blueprinter::Errors::CircularInclude))
    end
  end
end
