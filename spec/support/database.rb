database = Gemika::Database.new
database.connect


database.rewrite_schema! do

  create_table :records do |t|
    t.string :persisted_string
    t.integer :persisted_integer
    t.datetime :persisted_time
    t.date :persisted_date
    t.boolean :persisted_boolean
  end

  create_table :children do |t|
    t.integer :record_id
    t.string :persisted_string
    t.boolean :nice
  end

  create_table :associated_records do |t|
    t.integer :base_record_id
    t.string :persisted_string
  end

  create_table :pictures do |t|
    t.integer :imageable_id
    t.string :imageable_type
  end

  create_table :uuid_records, id: false do |t|
    t.string :id, primary_key: true, limit: 100
    t.string :persisted_string
  end

  create_table :sti_records do |t|
    t.string :persisted_string
    t.string :type
  end

  create_table :other_records do |t|
    t.string :other_string
  end

  create_table :approval_materials do |t|
    t.string :business_scope, null: false
    t.string :status, null: false
    t.integer :sort_rank, null: false
  end

  create_table :approval_reviews do |t|
    t.integer :material_id, null: false
    t.string :role, null: false
    t.string :status, null: false
  end

end
