# frozen_string_literal: true

describe Grape::Endpoint do
  subject { Class.new(Grape::API) }

  let(:app) { subject }
  let(:receipts) { [] }

  def post_json(path, body)
    post path, body.to_json, 'CONTENT_TYPE' => 'application/json'
  end

  # A param inherited from a parent namespace and one an endpoint renames
  # onto it with +as:+ are aliases of one source: +declared+ files both
  # under the same key.
  describe 'params aliased to the same declared key' do
    before do
      issued = receipts
      subject.format :json
      subject.namespace :archive do
        params do
          optional :source, type: String
        end
        params do
          optional :receipt_source, type: String, as: :source
        end
        post 'receipts' do
          issued << declared(params)[:source]
          { declared: declared(params), source: params[:source], receipt_source: params[:receipt_source] }
        end
      end
    end

    it 'hands the application the value of the only field an old client sends' do
      post_json '/archive/receipts', source: 'parent'
      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)['declared']).to eq('source' => 'parent')
      expect(receipts).to eq(['parent'])
    end

    it 'hands the application the value of the renamed field alone' do
      post_json '/archive/receipts', receipt_source: 'child'
      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)['declared']).to eq('source' => 'child')
      expect(receipts).to eq(['child'])
    end

    it 'hands the application the value both fields agree on' do
      post_json '/archive/receipts', source: 'same', receipt_source: 'same'
      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)['declared']).to eq('source' => 'same')
      expect(receipts).to eq(['same'])
    end

    it 'answers 400 to contradictory fields and does not run the endpoint' do
      post_json '/archive/receipts', source: 'parent', receipt_source: 'child'
      expect(last_response.status).to eq(400)
      expect(JSON.parse(last_response.body)['error']).to eq('receipt_source, source are in conflict')
      expect(receipts).to be_empty
    end

    it 'answers 400 to contradictory fields sent in the opposite order' do
      post_json '/archive/receipts', receipt_source: 'child', source: 'parent'
      expect(last_response.status).to eq(400)
      expect(receipts).to be_empty
    end

    it 'keeps both fields readable on the raw params' do
      post_json '/archive/receipts', source: 'same', receipt_source: 'same'
      json = JSON.parse(last_response.body)
      expect(json['source']).to eq('same')
      expect(json['receipt_source']).to eq('same')
    end

    it 'documents both params on the route' do
      route = subject.routes.find { |r| r.request_method == 'POST' }
      expect(route.params.keys).to include('source', 'receipt_source')
    end
  end

  describe 'params aliased in the opposite declaration order' do
    before do
      subject.format :json
      subject.params do
        optional :receipt_source, type: String, as: :source
      end
      subject.params do
        optional :source, type: String
      end
      subject.post 'receipts' do
        declared(params)
      end
    end

    it 'hands the application the value of the only field sent' do
      post_json '/receipts', source: 'parent'
      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)).to eq('source' => 'parent')
    end

    it 'hands the application the value of the renamed field alone' do
      post_json '/receipts', receipt_source: 'child'
      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)).to eq('source' => 'child')
    end

    it 'answers 400 to contradictory fields' do
      post_json '/receipts', source: 'parent', receipt_source: 'child'
      expect(last_response.status).to eq(400)
      expect(JSON.parse(last_response.body)['error']).to eq('receipt_source, source are in conflict')
    end
  end

  describe 'a param aliased inside a given' do
    before do
      subject.format :json
      subject.params do
        requires :source, type: String
        optional :legacy, type: String
        given :legacy do
          optional :receipt_source, type: String, as: :source
        end
      end
      subject.post 'receipts' do
        declared(params, evaluate_given: true)
      end
    end

    it 'answers 400 to contradictory fields when the given is met' do
      post_json '/receipts', source: 'parent', receipt_source: 'child', legacy: 'yes'
      expect(last_response.status).to eq(400)
      expect(JSON.parse(last_response.body)['error']).to eq('receipt_source, source are in conflict')
    end

    it 'takes no part in the request when the given is not met' do
      post_json '/receipts', source: 'parent', receipt_source: 'child'
      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)).to eq('source' => 'parent', 'legacy' => nil)
    end
  end

  describe 'a required aliased param left out' do
    before do
      issued = receipts
      subject.format :json
      subject.params do
        requires :source, type: String
        optional :receipt_source, type: String, as: :source
      end
      subject.post 'receipts' do
        issued << declared(params)[:source]
        declared(params)
      end
    end

    it 'answers 400 and does not run the endpoint' do
      post_json '/receipts', receipt_source: 'child'
      expect(last_response.status).to eq(400)
      expect(JSON.parse(last_response.body)['error']).to eq('source is missing')
      expect(receipts).to be_empty
    end
  end

  describe 'a route whose params do not alias' do
    before do
      subject.format :json
      subject.namespace :archive do
        params do
          requires :source, type: String
        end
        params do
          optional :receipt_source, type: String, as: :source
        end
        post 'receipts' do
          declared(params)
        end
        params do
          requires :source, type: String
        end
        get 'status' do
          declared(params)
        end
      end
    end

    it 'answers its own requests independently of the aliasing route' do
      get '/archive/status', source: 'parent'
      expect(last_response).to be_successful
      expect(JSON.parse(last_response.body)).to eq('source' => 'parent')

      post_json '/archive/receipts', source: 'parent', receipt_source: 'child'
      expect(last_response.status).to eq(400)

      get '/archive/status', source: 'parent'
      expect(last_response).to be_successful
      expect(JSON.parse(last_response.body)).to eq('source' => 'parent')
    end
  end

  describe 'declared options on aliased params' do
    before do
      subject.format :json
      subject.params do
        optional :source, type: String
        optional :receipt_source, type: String, as: :source
      end
      subject.post 'receipts' do
        {
          missing: declared(params, include_missing: false),
          stringified: declared(params, stringify: true)
        }
      end
    end

    it 'files the sent value under the key with include_missing: false' do
      post_json '/receipts', source: 'parent'
      expect(JSON.parse(last_response.body)['missing']).to eq('source' => 'parent')
    end

    it 'files the sent value under the string key' do
      post_json '/receipts', receipt_source: 'child'
      expect(JSON.parse(last_response.body)['stringified']).to eq('source' => 'child')
    end
  end

  describe 'a source inherited through nested namespaces' do
    let(:receipts) { [] }

    before do
      ledger = receipts
      subject.format :json
      subject.namespace :archive do
        params do
          optional :source, type: String
        end

        namespace :receipts do
          params do
            optional :receipt_source, type: String, as: :source
          end

          post 'issue' do
            reference = declared(params)[:source]
            ledger << {
              reference:,
              raw_source: params[:source],
              receipt_source: params[:receipt_source]
            }
            { reference:, receipt: ledger.last }
          end
        end
      end
    end

    it 'records the parent field alone in the receipt reference' do
      post_json '/archive/receipts/issue', source: 'parent-reference'

      expect(last_response).to be_created
      body = JSON.parse(last_response.body)
      expect(body['reference']).to eq('parent-reference')
      expect(receipts.first[:reference]).to eq('parent-reference')
      expect(receipts.first[:raw_source]).to eq('parent-reference')
      expect(receipts.first[:receipt_source]).to be_nil
    end

    it 'records the renamed child field alone and keeps both raw params readable' do
      post_json '/archive/receipts/issue', receipt_source: 'child-reference'

      expect(last_response).to be_created
      body = JSON.parse(last_response.body)
      expect(body['reference']).to eq('child-reference')
      expect(receipts.first[:reference]).to eq('child-reference')
      expect(receipts.first[:raw_source]).to be_nil
      expect(receipts.first[:receipt_source]).to eq('child-reference')
    end

    it 'records the value both fields agree on' do
      post_json '/archive/receipts/issue', source: 'same-reference', receipt_source: 'same-reference'

      expect(last_response).to be_created
      expect(receipts.first[:reference]).to eq('same-reference')
    end

    it 'rejects contradictory fields in either JSON field order without a receipt' do
      contradictory_payloads = [
        { source: 'parent-reference', receipt_source: 'child-reference' },
        { receipt_source: 'child-reference', source: 'parent-reference' }
      ]

      contradictory_payloads.each do |payload|
        post_json '/archive/receipts/issue', payload
        expect(last_response.status).to eq(400)
        expect(JSON.parse(last_response.body)['error']).to eq('receipt_source, source are in conflict')
      end

      expect(receipts).to be_empty
    end
  end

  describe 'defaults on one side of an aliased group' do
    it 'prefers an explicitly sent parent over the renamed child default' do
      subject.format :json
      subject.params do
        optional :source, type: String
        optional :receipt_source, type: String, as: :source, default: 'child-default'
      end
      subject.post 'receipts' do
        { source: declared(params)[:source] }
      end

      post_json '/receipts', source: 'parent'

      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)).to eq('source' => 'parent')
    end

    it 'prefers an explicitly sent renamed child over the parent default' do
      subject.format :json
      subject.params do
        optional :receipt_source, type: String, as: :source
        optional :source, type: String, default: 'parent-default'
      end
      subject.post 'receipts' do
        { source: declared(params)[:source] }
      end

      post_json '/receipts', receipt_source: 'child'

      expect(last_response).to be_created
      expect(JSON.parse(last_response.body)).to eq('source' => 'child')
    end
  end

  describe 'one aliased declaration among a thousand routes' do
    let(:receipts) { [] }

    before do
      ledger = receipts
      subject.format :json

      1000.times do |index|
        subject.get "/routes/#{index}" do
          { index: }
        end
      end

      subject.namespace :archive do
        params do
          optional :source, type: String
        end
        params do
          optional :receipt_source, type: String, as: :source
        end
        post 'receipts' do
          ledger << declared(params)[:source]
          { reference: declared(params)[:source] }
        end
      end
    end

    it 'keeps unrelated routes stable on first and repeated requests' do
      get '/routes/0'
      expect(last_response).to be_successful
      expect(JSON.parse(last_response.body)).to eq('index' => 0)

      get '/routes/999'
      expect(last_response).to be_successful
      expect(JSON.parse(last_response.body)).to eq('index' => 999)

      get '/routes/0'
      expect(last_response).to be_successful
      expect(JSON.parse(last_response.body)).to eq('index' => 0)

      post_json '/archive/receipts', receipt_source: 'child'
      expect(last_response).to be_created
      expect(receipts).to eq(['child'])

      post_json '/archive/receipts', source: 'parent'
      expect(last_response).to be_created
      expect(receipts).to eq(%w[child parent])

      post_json '/archive/receipts', source: 'same', receipt_source: 'same'
      expect(last_response).to be_created
      expect(receipts).to eq(%w[child parent same])

      post_json '/archive/receipts', source: 'parent', receipt_source: 'child'
      expect(last_response.status).to eq(400)

      get '/routes/999'
      expect(last_response).to be_successful
      expect(JSON.parse(last_response.body)).to eq('index' => 999)
      expect(receipts).to eq(%w[child parent same])
    end
  end
end
