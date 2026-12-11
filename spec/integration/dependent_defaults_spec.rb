# Usecase: A form object whose reply date defaults from other inputs.
# The default follows its inputs until the user explicitly assigns a value.

require 'spec_helper'

module DependentDefaultsSpec

  class ApplicationForm < ActiveType::Object

    attribute :source, :string
    attribute :shift, :string
    attribute :category, :string
    attribute :reply_date, :date, :default => proc { compute_reply_date }, :depends_on => [:source, :shift, :category]
    attribute :comment, :string

    validates :comment, :presence => true

    attr_reader :default_evaluations

    def initialize(*)
      super
      @default_evaluations = 0
    end

    private

    def compute_reply_date
      @default_evaluations += 1
      days = 0
      days += 1 if source == 'phone'
      days += 2 if shift == 'night'
      days += 4 if category == 'vip'
      Date.current + days
    end

  end

end

describe DependentDefaultsSpec::ApplicationForm do

  def submit(form, params)
    form.assign_attributes(params)
    form.valid?
    form
  end

  it 'defaults the reply date from the current inputs' do
    form = DependentDefaultsSpec::ApplicationForm.new(:source => 'phone', :shift => 'night', :category => 'vip')
    expect(form.reply_date).to eq(Date.current + 7)
  end

  it 'recomputes the default when the form is re-submitted with a changed source' do
    form = DependentDefaultsSpec::ApplicationForm.new(:source => 'phone')
    expect(form.reply_date).to eq(Date.current + 1)

    submit(form, :source => 'email', :comment => 'hi')
    expect(form.reply_date).to eq(Date.current)
  end

  it 'keeps user input when validation fails and the form is re-rendered' do
    form = DependentDefaultsSpec::ApplicationForm.new
    submit(form, :source => 'phone', :reply_date => '2030-01-02', :comment => '')

    expect(form).to_not be_valid
    expect(form.reply_date).to eq(Date.new(2030, 1, 2))
    expect(form.source).to eq('phone')
  end

  it 'keeps a manually entered reply date when dependencies change afterwards' do
    form = DependentDefaultsSpec::ApplicationForm.new
    submit(form, :reply_date => '2030-01-02', :comment => 'hi')
    submit(form, :source => 'phone', :shift => 'night')

    expect(form.reply_date).to eq(Date.new(2030, 1, 2))
  end

  it 'keeps a cleared reply date cleared when dependencies change' do
    form = DependentDefaultsSpec::ApplicationForm.new
    submit(form, :reply_date => '', :comment => 'hi')
    expect(form.reply_date).to be_nil

    submit(form, :source => 'phone')
    expect(form.reply_date).to be_nil
  end

  it 'computes the default in the current time zone' do
    Time.use_zone('Hawaii') do
      form = DependentDefaultsSpec::ApplicationForm.new
      expect(form.reply_date).to eq(Date.current)
    end

    Time.use_zone('Tokyo') do
      form = DependentDefaultsSpec::ApplicationForm.new
      expect(form.reply_date).to eq(Date.current)
    end
  end

  it 'recomputes a default lazily in the time zone active when it is read' do
    form = Time.use_zone('Hawaii') do
      DependentDefaultsSpec::ApplicationForm.new
    end

    Time.use_zone('Tokyo') do
      form.source = 'phone'
      expect(form.reply_date).to eq(Date.current + 1)
    end
  end

  it 'only recomputes the defaults actually affected by a changed input' do
    forms = Array.new(10) { DependentDefaultsSpec::ApplicationForm.new(:source => 'email') }
    forms.each(&:reply_date) # compute and cache every default once
    evaluations_before = forms.sum(&:default_evaluations)

    forms[3].source = 'phone'

    # The 9 untouched forms keep their cached default and are not recomputed.
    expect(forms.sum(&:default_evaluations)).to eq(evaluations_before)
    expect(forms[3].reply_date).to eq(Date.current + 1)
    expect(forms.sum(&:default_evaluations)).to eq(evaluations_before + 1)

    # An explicitly assigned reply date is never recomputed.
    forms[7].reply_date = Date.new(2030, 1, 2)
    forms[7].source = 'phone'
    expect(forms[7].reply_date).to eq(Date.new(2030, 1, 2))
    expect(forms.sum(&:default_evaluations)).to eq(evaluations_before + 1)
  end

end
