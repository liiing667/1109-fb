# frozen_string_literal: true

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
    let(:child_view_collection) { Blueprinter::ViewCollection.new }

    before do
      parent_view_collection[:view] << new_field
    end

    it 'exposes the parent fields dynamically without copying them into its own views' do
      child_view_collection.inherit(parent_view_collection)
      expect(child_view_collection.fields_for(:view)).to include(new_field)
      expect(child_view_collection.views).not_to have_key(:view)
    end

    it 'picks up fields added to the parent after inheritance' do
      child_view_collection.inherit(parent_view_collection)
      child_view_collection.fields_for(:view)

      late_field = MockField.new(:late_field)
      parent_view_collection[:view] << late_field
      parent_view_collection.invalidate_cache!

      expect(child_view_collection.fields_for(:view)).to include(new_field, late_field)
    end

    it 'keeps a same-named field the child replaced when the parent is rebuilt' do
      # Same output name as the parent's view_field, but a different method/definition owned by the child.
      replacement = MockField.new(:replaced_method, :view_field)
      child_view_collection[:view] << replacement
      child_view_collection.inherit(parent_view_collection)

      parent_view_collection[:view] << MockField.new(:another)
      parent_view_collection.invalidate_cache!

      field = child_view_collection.fields_for(:view).find { |f| f.name == :view_field }
      expect(field).to eq(replacement)
    end

    it 'keeps a field the child explicitly excluded when the parent is rebuilt' do
      child_view_collection.inherit(parent_view_collection)
      child_view_collection[:view].exclude_field(:new_field)
      child_view_collection.invalidate_cache!

      parent_view_collection[:view] << MockField.new(:another)
      parent_view_collection.invalidate_cache!

      expect(child_view_collection.fields_for(:view).map(&:name)).not_to include(:new_field)
      expect(child_view_collection.fields_for(:view).map(&:name)).to include(:another)
    end

    it 'does not mutate the parent when the child declares fields' do
      child_view_collection.inherit(parent_view_collection)
      child_view_collection[:default] << view_field

      expect(parent_view_collection.fields_for(:default)).not_to include(view_field)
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

    it 'publishes a new frozen snapshot instead of mutating the old one' do
      snapshot_before = view_collection.current_snapshot
      expect(snapshot_before).to be_frozen

      view << new_field
      view_collection.invalidate_cache!

      snapshot_after = view_collection.current_snapshot
      expect(snapshot_after).not_to equal(snapshot_before)
      expect(snapshot_after).to be_frozen
      # The previously published snapshot stays complete and untouched.
      expect(snapshot_before[:fields][:view]).not_to include(new_field)
      expect(snapshot_after[:fields][:view]).to include(new_field)
    end

    it 'bumps the generation on each invalidation' do
      expect { view_collection.invalidate_cache! }.to change(view_collection, :generation).by(1)
    end

    it 'rebuilds descendants when a parent changes but leaves unrelated collections cached' do
      parent = Blueprinter::ViewCollection.new
      parent[:default] << default_field

      child = Blueprinter::ViewCollection.new
      child.inherit(parent)

      grandchild = Blueprinter::ViewCollection.new
      grandchild.inherit(child)

      unrelated = Blueprinter::ViewCollection.new
      unrelated[:default] << new_field
      unrelated_snapshot = unrelated.current_snapshot

      parent_snapshot = parent.current_snapshot
      child_snapshot = child.current_snapshot
      grandchild_snapshot = grandchild.current_snapshot

      added = MockField.new(:added_by_parent)
      parent[:default] << added
      parent.invalidate_cache!

      aggregate_failures do
        expect(parent.current_snapshot).not_to equal(parent_snapshot)
        expect(child.current_snapshot).not_to equal(child_snapshot)
        expect(grandchild.current_snapshot).not_to equal(grandchild_snapshot)
        expect(unrelated.current_snapshot).to equal(unrelated_snapshot)

        expect(grandchild.fields_for(:default)).to include(added)
      end
    end

    it 'keeps each response on one snapshot when a view is loaded mid-query' do
      parent = Blueprinter::ViewCollection.new
      parent[:default] << default_field
      child = Blueprinter::ViewCollection.new
      child.inherit(parent)

      snapshot = child.current_snapshot

      # A parent-only view appears after the child snapshot was published.
      parent[:late_view] << new_field
      parent.invalidate_cache!

      # The captured snapshot remains internally consistent; a fresh read sees the newly loaded view.
      expect(snapshot[:fields]).not_to have_key(:late_view)
      expect(child.view?(:late_view)).to eq(true)
      expect(child.fields_for(:late_view)).to include(new_field)
    end
  end
end
