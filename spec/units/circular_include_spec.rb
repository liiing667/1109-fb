# frozen_string_literal: true

require 'blueprinter/errors/circular_include'

describe Blueprinter::Errors::CircularInclude do
  it 'is a BlueprinterError so generic rescue blocks keep catching it' do
    expect(described_class.new([:a, :b, :a])).to be_a(Blueprinter::BlueprinterError)
  end

  it 'renders the full include chain in its message' do
    error = described_class.new([:api_v1, :shared, :api_v1])

    expect(error.message).to eq(
      'Circular include_view dependency detected: :api_v1 -> :shared -> :api_v1'
    )
  end

  it 'renders a self-include as a one-view loop' do
    error = described_class.new([:view, :view])

    expect(error.message).to eq(
      'Circular include_view dependency detected: :view -> :view'
    )
  end
end
