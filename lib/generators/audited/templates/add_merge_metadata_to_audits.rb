# frozen_string_literal: true

class <%= migration_class_name %> < <%= migration_parent %>
  def self.up
    add_column :audits, :merge_metadata, :text
  end

  def self.down
    remove_column :audits, :merge_metadata
  end
end
