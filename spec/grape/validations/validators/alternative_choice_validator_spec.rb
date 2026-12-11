# frozen_string_literal: true

module AlternativeChoiceSpec
  module_function

  def reset!
    @handler_calls = 0
    @internal_calls = 0
    @rows = []
  end

  def handler_call_count
    @handler_calls ||= 0
  end

  def internal_call_count
    @internal_calls ||= 0
  end

  def handler_provider
    -> { @handler_calls = handler_call_count + 1; 'H-PARENT-SERVICE' }
  end

  def internal_provider
    -> { @internal_calls = internal_call_count + 1; 'I-PARENT-SERVICE' }
  end

  def persisted_rows
    @rows ||= []
  end

  def save_rows(rows)
    rows.each { |row| persisted_rows << row.dup }
  end
end

describe Grape::Validations::Validators::AlternativeChoiceValidator do
  describe 'batch sign-off HTTP contract' do
    let(:app) do
      Class.new(Grape::API) do
        format :json

        rescue_from Grape::Exceptions::ValidationErrors do |error|
          receipts = error.errors.map do |paths, violations|
            path_list = Array(paths)
            row = path_list.filter_map { |path| path[/items\[(\d+)\]/, 1] }.first&.to_i
            fields = path_list.flat_map do |path|
              path.scan(/\[([^\]]+)\]/).map(&:first)
            end
            fields = fields.reject { |part| part.match?(/\A\d+\z/) }.uniq
            { row:, fields:, messages: violations.map(&:message) }
          end

          error!({ error: 'batch_signoff_rejected', receipts: }, 400)
        end

        helpers do
          def normalize_identifier(value)
            value.is_a?(String) && value.empty? ? nil : value
          end
        end

        params do
          optional :default_choice, type: Hash do
            optional :selected, type: String
            optional :handler_number, type: String
            optional :internal_registration_number, type: String
          end

          requires :items, type: Array do
            optional :handler_number, type: String
            optional :internal_registration_number, type: String
            alternative_choice :handler_number, :internal_registration_number,
                                parent: :default_choice,
                                providers: {
                                  handler_number: AlternativeChoiceSpec.handler_provider,
                                  internal_registration_number: AlternativeChoiceSpec.internal_provider
                                }
          end
        end

        post '/batch-signoffs' do
          rows = params[:items].map.with_index do |item, index|
            {
              row: index,
              handler_number: normalize_identifier(item[:handler_number]),
              internal_registration_number: normalize_identifier(item[:internal_registration_number])
            }
          end
          AlternativeChoiceSpec.save_rows(rows)
          { accepted: true, rows: }
        end
      end
    end

    before { AlternativeChoiceSpec.reset! }

    def submit(payload)
      post_with_json '/batch-signoffs', payload
    end

    def response_body
      JSON.parse(last_response.body)
    end

    def receipts
      response_body.fetch('receipts')
    end

    it 'rejects explicit blanks when no effective choice remains and names the row and fields' do
      submit(items: [{ handler_number: '', internal_registration_number: '' }])

      expect(last_response.status).to eq(400)
      receipt = receipts.first
      expect(receipt['row']).to eq(0)
      expect(receipt['fields']).to contain_exactly('handler_number', 'internal_registration_number')
      expect(receipt['messages'].join).to include('must provide one alternative identifier')
      expect(AlternativeChoiceSpec.persisted_rows).to be_empty
    end

    it 'accepts one real handler choice and stores the business row' do
      submit(items: [{ handler_number: 'H-001' }])

      expect(last_response.status).to eq(201)
      expect(response_body['rows']).to eq([
        { 'row' => 0, 'handler_number' => 'H-001', 'internal_registration_number' => nil }
      ])
      expect(AlternativeChoiceSpec.persisted_rows).to eq([
        { row: 0, handler_number: 'H-001', internal_registration_number: nil }
      ])
      expect(AlternativeChoiceSpec.handler_call_count).to eq(0)
      expect(AlternativeChoiceSpec.internal_call_count).to eq(0)
    end

    it 'accepts one real internal registration choice' do
      submit(items: [{ internal_registration_number: 'I-001' }])

      expect(last_response.status).to eq(201)
      expect(response_body['rows'][0]).to eq(
        'row' => 0, 'handler_number' => nil, 'internal_registration_number' => 'I-001'
      )
    end

    it 'rejects two real choices and identifies the array row and both fields' do
      submit(items: [{ handler_number: 'H-DUP', internal_registration_number: 'I-DUP' }])

      expect(last_response.status).to eq(400)
      receipt = receipts.first
      expect(receipt['row']).to eq(0)
      expect(receipt['fields']).to contain_exactly('handler_number', 'internal_registration_number')
      expect(receipt['messages'].join).to include('select only one alternative identifier')
      expect(AlternativeChoiceSpec.persisted_rows).to be_empty
    end

    it 'keeps an explicit blank beside a real choice and isolates adjacent array rows' do
      submit(items: [
        { internal_registration_number: 'I-FIRST' },
        { handler_number: 'H-SECOND', internal_registration_number: '' }
      ])

      expect(last_response.status).to eq(201)
      rows = response_body['rows']
      expect(rows[0]).to eq(
        'row' => 0, 'handler_number' => nil, 'internal_registration_number' => 'I-FIRST'
      )
      expect(rows[1]).to eq(
        'row' => 1, 'handler_number' => 'H-SECOND', 'internal_registration_number' => nil
      )
      expect(rows[1]['internal_registration_number']).not_to eq('I-FIRST')
      expect(AlternativeChoiceSpec.persisted_rows[1][:internal_registration_number]).to be_nil
    end

    it 'uses a complete parent selection as the default without calling either service' do
      submit(
        default_choice: { handler_number: 'H-PARENT-EXPLICIT' },
        items: [{}]
      )

      expect(last_response.status).to eq(201)
      expect(response_body['rows'][0]).to eq(
        'row' => 0,
        'handler_number' => 'H-PARENT-EXPLICIT',
        'internal_registration_number' => nil
      )
      expect(AlternativeChoiceSpec.handler_call_count).to eq(0)
      expect(AlternativeChoiceSpec.internal_call_count).to eq(0)
    end

    it 'calls only the selected parent mechanism default service and does not override row choices' do
      submit(
        default_choice: { selected: 'handler_number' },
        items: [{}, { internal_registration_number: 'I-ROW' }]
      )

      expect(last_response.status).to eq(201)
      expect(response_body['rows']).to eq([
        { 'row' => 0, 'handler_number' => 'H-PARENT-SERVICE', 'internal_registration_number' => nil },
        { 'row' => 1, 'handler_number' => nil, 'internal_registration_number' => 'I-ROW' }
      ])
      expect(AlternativeChoiceSpec.handler_call_count).to eq(1)
      expect(AlternativeChoiceSpec.internal_call_count).to eq(0)
    end

    it 'reports a conflict on the later array row instead of borrowing an earlier value' do
      submit(items: [
        { internal_registration_number: 'I-OK' },
        { handler_number: 'H-BAD', internal_registration_number: 'I-BAD' }
      ])

      expect(last_response.status).to eq(400)
      receipt = receipts.find { |item| item['row'] == 1 }
      expect(receipt).not_to be_nil
      expect(receipt['fields']).to contain_exactly('handler_number', 'internal_registration_number')
      expect(AlternativeChoiceSpec.persisted_rows).to be_empty
    end

    it 'still runs the declared String type checks on invalid branches' do
      submit(items: [{ handler_number: ['NOT-A-STRING'], internal_registration_number: 'I-OK' }])

      expect(last_response.status).to eq(400)
      expect(response_body['receipts'].to_json).to include('handler_number')
      expect(response_body['receipts'].to_json).to include('is invalid')
      expect(AlternativeChoiceSpec.persisted_rows).to be_empty
    end
  end

  describe 'legacy usage without the coordinated convention' do
    let(:app) do
      Class.new(Grape::API) do
        format :json

        params do
          requires :items, type: Array do
            optional :handler_number, type: String
            optional :internal_registration_number, type: String
            exactly_one_of :handler_number, :internal_registration_number
          end
        end

        post '/legacy-batch-signoffs' do
          { accepted: true, rows: params[:items] }
        end
      end
    end

    it 'accepts one ordinary real choice' do
      post '/legacy-batch-signoffs', items: [{ handler_number: 'H-LEGACY' }]

      expect(last_response.status).to eq(201)
      expect(JSON.parse(last_response.body)['rows'][0]['handler_number']).to eq('H-LEGACY')
    end

    it 'keeps the existing presence-based exactly-one behavior for an explicit blank' do
      post_with_json '/legacy-batch-signoffs',
                     items: [{ handler_number: 'H-LEGACY', internal_registration_number: '' }]

      expect(last_response.status).to eq(400)
      errors = JSON.parse(last_response.body)
      params = errors.flat_map { |error| error['params'] }
      expect(params).to include(
        'items[0][handler_number]',
        'items[0][internal_registration_number]'
      )
    end

    it 'keeps the existing String coercion rejection' do
      post_with_json '/legacy-batch-signoffs', items: [{ handler_number: ['BAD'] }]

      expect(last_response.status).to eq(400)
      expect(last_response.body).to include('items[0][handler_number]')
      expect(last_response.body).to include('is invalid')
    end
  end
end
