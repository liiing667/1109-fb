require "spec_helper"

describe Audited::History do
  let(:user_class) { Models::ActiveRecord::User }
  let(:company_class) { Models::ActiveRecord::Company }
  let(:limited_user_class) { Models::ActiveRecord::MaxAuditsUser }

  around do |example|
    Audited::Audit.where(auditable_type: [user_class.name, limited_user_class.name, company_class.name]).delete_all
    user_class.delete_all
    company_class.delete_all
    example.run
    Audited::Audit.where(auditable_type: [user_class.name, limited_user_class.name, company_class.name]).delete_all
    user_class.delete_all
    company_class.delete_all
  end

  describe ".preview" do
    it "reconstructs one retained point item by item and keeps current values separate" do
      user = user_class.create!(name: "审批材料 A", username: "approval-a")
      user.update!(name: "审批材料 A-2", status: :reliable)
      user.update!(name: "审批材料 A 当前", username: "approval-a-final", status: :banned)

      target = user.audits.find_by(version: 2)
      preview = Audited::History.preview(audit: target, preview: true)

      expect(preview).to be_complete
      expect(preview).to be_preview
      expect(preview.persisted?).to be false
      expect(preview.attributes["name"]).to eq("审批材料 A-2")
      expect(preview.attributes["username"]).to eq("approval-a")
      expect(preview.record.name).to eq("审批材料 A-2")
      expect(preview.record).to be_reliable
      expect(preview.current_record.name).to eq("审批材料 A 当前")
      expect(preview.current_record.username).to eq("approval-a-final")

      name_change = preview.replay_plan[:changes].find { |change| change[:attribute] == "name" }
      expect(name_change[:from]).to eq("审批材料 A 当前")
      expect(name_change[:to]).to eq("审批材料 A-2")
      expect(preview.replay_plan[:action]).to eq(:update)
      expect(preview.replay_plan[:preview_write_performed]).to be false
    end

    it "does not write to the database while building the preview" do
      user = user_class.create!(name: "预览无写库", username: "preview-write")
      user.update!(name: "预览历史值")
      target = user.audits.find_by(version: 2)

      audit_count = Audited::Audit.count
      user_count = user_class.count
      preview = target.history_preview
      preview.record.name = "只存在于内存中的修改"

      expect(Audited::Audit.count).to eq(audit_count)
      expect(user_class.count).to eq(user_count)
      expect(target.reload.audited_changes["name"]).to eq(["预览无写库", "预览历史值"])
    end

    it "returns an unavailable report for a point without an audit" do
      preview = Audited::History.preview(
        auditable_type: user_class.name,
        auditable_id: 999_999_999,
        version: 1
      )

      expect(preview).to be_unavailable
      expect(preview.audit).to be_nil
      expect(preview.to_h[:status]).to eq("unavailable")
    end

    it "can omit the current database record" do
      user = user_class.create!(name: "不加载当前", username: "no-current")
      user.update!(name: "历史值")
      target = user.audits.find_by(version: 2)

      preview = target.history_preview(include_current: false)

      expect(preview.current_record).to be_nil
      expect(preview.record.name).to eq("历史值")
      expect(preview.replay_plan[:changes]).to eq([])
    end

    it "reports exact missing coverage when the baseline audit was removed" do
      user = user_class.create!(name: "缺少基线", username: "missing-baseline")
      user.update!(name: "只有更新记录")
      Audited::Audit.where(
        auditable_type: user_class.name,
        auditable_id: user.id,
        action: "create"
      ).delete_all

      target = user.audits.reload.last
      preview = target.history_preview

      expect(preview).to be_partial
      expect(preview.attributes["name"]).to eq("只有更新记录")
      expect(preview.coverage[:missing_versions]).to eq([1])
      expect(preview.coverage[:missing_attributes]).to include("username")
      expect(preview.coverage[:reasons]).to include("missing_baseline")
    end
  end

  describe "retention truncation boundary" do
    after { limited_user_class.audited_options[:max_audits] = 5 }

    it "keeps the merged prefix reconstructable and marks a deleted inner version as non-exact" do
      user = limited_user_class.create!(name: "V1", username: "boundary")
      user.update!(name: "V2")
      user.update!(name: "V3")
      user.update!(name: "V4")

      limited_user_class.audited_options[:max_audits] = 3
      user.update!(favourite_device: "Android Phone")

      expect(user.audits.order(:version).pluck(:version)).to eq([3, 4, 5])
      merged = user.audits.find_by(version: 3)

      expect(merged.comment).to include(Audited::Audit::COMBINED_AUDIT_NOTICE)
      metadata = Audited::Audit.merge_metadata(merged)
      expect(metadata["versions"]).to eq([1, 2, 3])
      expect(metadata["entries"]["name"]).to eq("change")

      merged_preview = merged.history_preview
      expect(merged_preview).to be_complete
      expect(merged_preview.attributes["name"]).to eq("V3")
      expect(merged_preview.record.name).to eq("V3")
      expect(merged_preview.coverage[:covered_versions]).to eq([1, 2, 3])
      expect(merged_preview.coverage[:missing_versions]).to eq([])

      expect(merged.revision.name).to eq("V3")
      expect(user.revision(3).name).to eq("V3")
      expect(user.revision(4).name).to eq("V4")
      expect(user.revision(5).name).to eq("V4")

      requested_inner_version = user.historical_preview(2)
      expect(requested_inner_version).to be_partial
      expect(requested_inner_version.audit.id).to eq(merged.id)
      expect(requested_inner_version.coverage[:requested_version]).to eq(2)
      expect(requested_inner_version.coverage[:requested_exact_audit]).to be false
      expect(requested_inner_version.coverage[:reasons]).to include("merged_requested_version")
      expect(requested_inner_version.attributes["name"]).to eq("V3")
      expect(user.revision(2)).to be_nil

      Audited::Audit.where(id: merged.id).update_all(merge_metadata: "{invalid-json")
      expect(Audited::Audit.merge_metadata(merged.reload)).to eq({})
    end
  end

  describe "delete and re-register with the same identifier" do
    it "separates the two lifecycles and flags the reused identifier" do
      company = company_class.create!(id: 910_001, name: "首次登记")
      company.update!(name: "首次历史值")
      old_update = company.audits.find_by(version: 2)
      company.destroy
      old_destroy = Audited::Audit.where(
        auditable_type: company_class.name,
        auditable_id: 910_001,
        action: "destroy"
      ).first

      reborn = company_class.create!(id: 910_001, name: "重登初始")
      reborn.update!(name: "重登后来值")
      new_update = Audited::Audit.where(
        auditable_type: company_class.name,
        auditable_id: 910_001,
        action: "update"
      ).order(id: :desc).first

      old_preview = old_update.history_preview
      expect(old_preview.record.name).to eq("首次历史值")
      expect(old_preview.current_record.name).to eq("重登后来值")
      expect(old_preview.coverage[:identity_reused]).to be true
      expect(old_preview).to be_complete
      expect(old_preview.replay_plan[:action]).to eq(:conflicting_lifecycle)

      destroy_preview = old_destroy.history_preview
      expect(destroy_preview.attributes["name"]).to eq("首次历史值")
      expect(destroy_preview.coverage[:identity_reused]).to be true

      new_preview = new_update.history_preview
      expect(new_preview.record.name).to eq("重登后来值")
      expect(new_preview.coverage[:identity_reused]).to be true
      expect(new_preview.coverage[:lifecycle_conflict]).to be false
      expect(new_preview).to be_complete
      expect(new_preview.replay_plan[:action]).to eq(:noop)
    end
  end

  describe "multiple objects" do
    it "previews a small batch of points without loading the auditable collection" do
      first = company_class.create!(name: "对象一")
      first.update!(name: "对象一历史值")
      second = company_class.create!(name: "对象二")
      second.update!(name: "对象二历史值")

      targets = [
        first.audits.find_by(version: 2),
        second.audits.find_by(version: 2)
      ]

      batch = Audited::History.preview_many(targets)
      expect(batch.size).to eq(2)
      expect(batch.map { |preview| preview.record.name }).to eq(["对象一历史值", "对象二历史值"])
      expect(batch.complete?).to be true

      by_audit_id = Audited::History.preview(audit_id: targets.first.id)
      expect(by_audit_id.audit.id).to eq(targets.first.id)

      by_audit_ids = Audited::History.preview_audit_ids(targets.map(&:id))
      expect(by_audit_ids.map { |preview| preview.audit.id }).to match_array(targets.map(&:id))
      expect(by_audit_ids.map { |preview| preview.record.name }).to match_array(["对象一历史值", "对象二历史值"])
    end
  end
end
