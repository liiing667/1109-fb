# encoding: utf-8
# frozen_string_literal: true

require 'spec_helper'

RSpec.describe Mail::Review do
  PDF_BASE64 = 'JVBERi0xLjQKMSAwIG9iago8PCAvVHlwZSAvQ2F0YWxvZyAvUGFnZXMgMiAwIFIgPj4KZW5kb2JqCjIgMCBvYmoKPDwgL1R5cGUgL1BhZ2VzIC9LaWRzIFszIDAgUl0gL0NvdW50IDEgPj4KZW5kb2JqCjMgMCBvYmoKPDwgL1R5cGUgL1BhZ2UgL1BhcmVudCAyIDAgUiAvTWVkaWFCb3ggWzAgMCA2MTIgNzkyXSAvQ29udGVudHMgNCAwIFIgL1Jlc291cmNlcyA8PCAvRm9udCA8PCAvRjEgNSAwIFIgPj4gPj4gPj4KZW5kb2JqCjQgMCBvYmoKPDwgL0xlbmd0aCA3MiA+PgpzdHJlYW0KQlQgL0YxIDI0IFRmIDcyIDcyMCBUZCAoQ29udHJhY3Qgc2lnbmF0dXJlIENSNzk0NTMpIFRqIEVUCmVuZHN0cmVhbQplbmRvYmoKNSAwIG9iago8PCAvVHlwZSAvRm9udCAvU3VidHlwZSAvVHlwZTEgL0Jhc2VGb250IC9IZWx2ZXRpY2EgPj4KZW5kb2JqCnRyYWlsZXIKPDwgL1Jvb3QgMSAwIFIgPj4KJSVFT0YK'.freeze

  TINY_PNG_BASE64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII='.freeze

  def contract_email
    <<~EMAIL
      From: Contract Review <contract@example.test>
      To: Mobile Review <mobile@example.test>, Web Review <web@example.test>
      Subject: Contract review with multilingual representation
      Message-ID: <contract-review-79453@example.test>
      Date: Fri, 12 Dec 2026 09:00:00 +0800
      MIME-Version: 1.0
      Content-Type: multipart/mixed; boundary="CR79453OUTER"

      --CR79453OUTER
      Content-Type: multipart/alternative; boundary="CR79453ALT"

      --CR79453ALT
      Content-Type: text/plain; charset=UTF-8
      Content-Language: zh-CN
      Content-Transfer-Encoding: 8bit

      合同审阅简版正文
      合同编号：HT-79453
      本页只展示合同的简版条款，签署文件位于下一层富交互表示中。

      --
      合同审阅助手（自动复核）
      签名下方说明：这是最初对照使用的页脚说明，转出再导入后必须逐项保留。

      --CR79453ALT
      Content-Type: multipart/related; boundary="CR79453REL"

      --CR79453REL
      Content-Type: text/html; charset=UTF-8
      Content-Language: zh-CN
      Content-Transfer-Encoding: quoted-printable

      <!doctype html><html lang="zh-CN"><body>
      <h1>合同审阅</h1>
      <p>内嵌签署文件：<a href="https://review.example.test/contracts/HT-79453/contract-signature.pdf">contract-signature.pdf</a></p>
      <img src="cid:cr79453-signature@example.test" alt="contract signature">
      </body></html>

      --CR79453REL
      Content-Type: application/pdf; name="contract-signature.pdf"
      Content-Disposition: inline; filename="contract-signature.pdf"
      Content-ID: <cr79453-signature@example.test>
      Content-Location: https://review.example.test/contracts/HT-79453/contract-signature.pdf
      Content-Transfer-Encoding: base64

      #{PDF_BASE64}
      --CR79453REL--
      --CR79453ALT--

      --CR79453OUTER
      Content-Type: message/rfc822
      Content-Transfer-Encoding: 8bit

      From: Forwarded Review <forward@example.test>
      To: Archive <archive@example.test>
      Subject: Forwarded contract interaction representation
      Message-ID: <cr79453-forward@example.test>
      MIME-Version: 1.0
      Content-Type: text/html; charset=UTF-8
      Content-Language: zh-CN

      <html><body><p>嵌套旧交互表示复用同一份签署资源：</p>
      <img src="https://review.example.test/contracts/HT-79453/contract-signature.pdf"></body></html>

      --CR79453OUTER
      Content-Type: application/octet-stream; name="large-contract.bin"
      Content-Disposition: attachment; filename="large-contract.bin"
      Content-Transfer-Encoding: base64

      <LARGE_ATTACHMENT_PLACEHOLDER>
      --CR79453OUTER--
    EMAIL
  end

  def short_name_email(language, body)
    <<~EMAIL
      From: Translation Desk <translations@example.test>
      To: Contract Review <review@example.test>
      Subject: Same short attachment name
      Message-ID: <short-name-#{language.gsub(/[^A-Za-z0-9]+/, '-').downcase}-79453@example.test>
      Date: Fri, 12 Dec 2026 10:00:00 +0800
      MIME-Version: 1.0
      Content-Type: multipart/mixed; boundary="SHORT79453"

      --SHORT79453
      Content-Type: text/plain; charset=UTF-8; name="contract-note.txt"
      Content-Language: #{language}
      Content-Disposition: attachment; filename="contract-note.txt"
      Content-Transfer-Encoding: 8bit

      #{body}

      --SHORT79453--
    EMAIL
  end

  def no_main_text_email
    <<~EMAIL
      From: Archive <archive@example.test>
      To: Review <review@example.test>
      Subject: Attachment only
      Message-ID: <no-body-79453@example.test>
      MIME-Version: 1.0
      Content-Type: multipart/mixed; boundary="NOBODY79453"

      --NOBODY79453
      Content-Type: image/png; name="pixel.png"
      Content-Disposition: inline; filename="pixel.png"
      Content-ID: <pixel-79453@example.test>
      Content-Transfer-Encoding: base64

      #{TINY_PNG_BASE64}
      --NOBODY79453
      Content-Type: application/pdf; name="only-contract.pdf"
      Content-Disposition: attachment; filename="only-contract.pdf"
      Content-Transfer-Encoding: base64

      #{PDF_BASE64}
      --NOBODY79453--
    EMAIL
  end

  def missing_preferred_language_email
    <<~EMAIL
      From: English Desk <en@example.test>
      To: Review <review@example.test>
      Subject: English only alternative
      Message-ID: <missing-language-79453@example.test>
      MIME-Version: 1.0
      Content-Type: multipart/alternative; boundary="MISSING79453"

      --MISSING79453
      Content-Type: text/plain; charset=UTF-8
      Content-Language: en-US
      Content-Transfer-Encoding: 8bit

      English simplified contract body. No Chinese translation is present.

      --MISSING79453
      Content-Type: text/html; charset=UTF-8
      Content-Language: en-US
      Content-Transfer-Encoding: 8bit

      <html><body>English rich representation.</body></html>
      --MISSING79453--
    EMAIL
  end

  it 'builds the same client-neutral review manifest for mobile and web' do
    mobile = described_class.build(Mail.new(contract_email), locale: 'zh-CN', client: :mobile)
    web = described_class.build(Mail.new(contract_email), locale: 'zh-CN', client: :web)

    expect(mobile[:format]).to eq(Mail::Review::FORMAT)
    expect(mobile[:selected_body][:id]).to eq('root/0/0')
    expect(mobile[:selected_body][:media_type]).to eq('text/plain')
    expect(mobile[:selected_body][:language]).to eq('zh-cn')
    expect(mobile[:selected_body][:text]).to include('合同审阅简版正文')
    expect(mobile[:selected_body][:text]).to include('签名下方说明')

    mobile_core = mobile.dup
    web_core = web.dup
    mobile_core.delete(:client)
    web_core.delete(:client)
    expect(mobile_core).to eq(web_core)

    parsed = JSON.parse(mobile.to_json)
    expect(parsed['format']).to eq(Mail::Review::FORMAT)
    expect(parsed['selected_body']['text']).to include('HT-79453')
  end

  it 'navigates from the selected plain body through the next alternative to the nested signature file' do
    manifest = described_class.build(Mail.new(contract_email), locale: 'zh-CN')
    navigation = manifest[:navigation]

    expect(navigation[:selected_id]).to eq('root/0/0')
    expect(navigation[:alternative_container_id]).to eq('root/0')
    expect(navigation[:next_alternative_id]).to eq('root/0/1')
    expect(navigation[:signature_document_id]).to eq('root/0/1/1')
    expect(navigation[:jump]).to include('signature_document')

    signature = manifest.find_item(navigation[:signature_document_key])
    expect(signature[:kind]).to eq(:inline_resource)
    expect(signature[:filename]).to eq('contract-signature.pdf')
    expect(signature[:content_id]).to eq('cr79453-signature@example.test')
    expect(signature[:content_location]).to eq(
      'https://review.example.test/contracts/HT-79453/contract-signature.pdf'
    )
  end

  it 'reads the committed realistic multilingual fixture' do
    mail = read_fixture('emails', 'review', 'contract_review.eml')
    manifest = described_class.build(mail, locale: 'zh-CN')

    expect(manifest[:selected_body][:text]).to include('合同审阅简版正文')
    expect(manifest[:navigation][:signature_document_id]).to eq('root/0/1/1')
    large = manifest[:attachments].find { |item| item[:filename] == 'large-contract.bin' }
    expect(large).not_to be_nil
    expect(large[:raw_size]).to be > 200_000
  end

  it 'exposes clickable attachment names and maps nested references to reused resources' do
    mail = Mail.new(contract_email)
    manifest = described_class.build(mail, locale: 'zh-CN')

    attachment_names = manifest[:attachments].map { |item| item[:filename] }
    expect(attachment_names).to include('large-contract.bin')

    resource = manifest[:resources].find { |entry| entry[:content_id] == 'cr79453-signature@example.test' }
    expect(resource).not_to be_nil
    expect(resource[:referenced_by].length).to eq(2)
    expect(resource[:reused]).to be(true)

    html_item = manifest.find_item('root/0/1/0')
    cid_reference = html_item[:references].find { |reference| reference[:kind] == :cid }
    location_reference = html_item[:references].find { |reference| reference[:kind] == :uri }
    expect(cid_reference[:resource_key]).to eq(resource[:key])
    expect(location_reference[:resolved]).to eq(resource[:content_location])

    forwarded_html = manifest.find_item('root/1/0/0')
    forwarded_reference = forwarded_html[:references].find { |reference| reference[:kind] == :uri }
    expect(forwarded_reference[:resource_key]).to eq(resource[:key])

    attached_rfc822 = mail.parts[1]
    expect(attached_rfc822.mime_type).to eq('message/rfc822')
    attached_manifest = described_class.build(attached_rfc822, locale: 'zh-CN')
    expect(attached_manifest[:selected_body][:text]).to include('嵌套旧交互表示复用同一份签署资源')
  end

  it 'shows different translations for two messages using the same short attachment name' do
    chinese = described_class.build(
      Mail.new(short_name_email('zh-CN', '这是同一短名称 contract-note.txt 的中文译文。')),
      locale: 'zh-CN'
    )
    french = described_class.build(
      Mail.new(short_name_email('fr-FR', 'Voici la traduction française du même nom court contract-note.txt.')),
      locale: 'fr-FR'
    )

    expect(chinese[:selected_body][:filename]).to eq('contract-note.txt')
    expect(french[:selected_body][:filename]).to eq('contract-note.txt')
    expect(chinese[:selected_body][:language]).to eq('zh-cn')
    expect(french[:selected_body][:language]).to eq('fr-fr')
    expect(chinese[:selected_body][:text]).to include('中文译文')
    expect(french[:selected_body][:text]).to include('traduction française')
    expect(chinese[:selected_body][:text]).not_to eq(french[:selected_body][:text])
  end

  it 'falls back through requested language tags and records the fallback reason' do
    manifest = described_class.build(
      Mail.new(missing_preferred_language_email),
      locale: %w[ja-JP en-US]
    )

    expect(manifest[:language_preferences]).to include('ja-jp', 'ja', 'en-us', 'en')
    expect(manifest[:selected_body][:language]).to eq('en-us')
    expect(manifest[:selected_body][:text]).to include('English simplified contract body')
    expect(manifest[:selected_body][:selection][:language_matched]).to be(true)
  end

  it 'handles a message without any main text' do
    manifest = described_class.build(Mail.new(no_main_text_email))

    expect(manifest[:selected_body]).to be_nil
    expect(manifest[:bodies]).to be_empty
    expect(manifest[:attachments].map { |item| item[:filename] }).to eq(['only-contract.pdf'])
    expect(manifest[:inline_resources].map { |item| item[:filename] }).to eq(['pixel.png'])
  end

  it 'uses the only available text representation when the preferred plain body is missing' do
    raw = <<~EMAIL
      From: Rich Only <html@example.test>
      To: Review <review@example.test>
      Subject: HTML only alternative
      Message-ID: <html-only-79453@example.test>
      MIME-Version: 1.0
      Content-Type: multipart/alternative; boundary="HTMLONLY79453"

      --HTMLONLY79453
      Content-Type: text/html; charset=UTF-8
      Content-Language: zh-CN
      Content-Transfer-Encoding: 8bit

      <html><body><p>只有 HTML 表示，没有简版正文。</p></body></html>
      --HTMLONLY79453--
    EMAIL

    manifest = described_class.build(Mail.new(raw), locale: 'zh-CN')
    expect(manifest[:selected_body][:media_type]).to eq('text/html')
    expect(manifest[:selected_body][:selection][:strategy]).to eq(:only_text_representation)
    expect(manifest[:selected_body][:text]).to include('只有 HTML 表示')
  end

  it 'can review a legacy non-MIME message with a signature footer' do
    legacy = <<~EMAIL
      From: Old Contract <old@example.test>
      To: Review <review@example.test>
      Subject: Legacy contract

      Legacy plain contract body.

      --
      Old reviewer
      签名下方说明：旧邮件的页脚仍然可以审阅。
    EMAIL

    manifest = described_class.build(Mail.new(legacy), locale: 'zh-CN')
    expect(manifest[:selected_body][:id]).to eq('root')
    expect(manifest[:selected_body][:text]).to include('Legacy plain contract body')
    expect(manifest[:signature_footer][:footer_note]).to include('旧邮件的页脚仍然可以审阅')
  end

  it 'does not decode a large binary attachment while building preview metadata' do
    large_body = ['A' * 200_000].pack('m')
    raw = contract_email.sub('<LARGE_ATTACHMENT_PLACEHOLDER>', large_body)
    mail = Mail.new(raw)
    large_attachment = mail.attachments.find { |part| part.filename == 'large-contract.bin' }
    expect(large_attachment).not_to be_nil

    allow(large_attachment).to receive(:decoded).and_call_original
    manifest = described_class.build(mail)

    expect(large_attachment).not_to have_received(:decoded)
    item = manifest.find_item(manifest[:attachments].first[:key])
    expect(item[:media_type]).to eq('application/octet-stream')
    expect(item[:raw_size]).to be > 200_000

    preview = Mail::Review::Node.new(large_attachment).read_binary
    expect(preview.bytesize).to eq(200_000)
  end

  it 'reconciles the review manifest after export and re-import' do
    mail = Mail.new(contract_email.sub('<LARGE_ATTACHMENT_PLACEHOLDER>', PDF_BASE64.lines.first(4).join))
    before = described_class.build(mail, locale: 'zh-CN')

    exported = mail.to_s
    expect(exported).to include('CR79453OUTER')

    after = described_class.build(Mail.new(exported), locale: 'zh-CN')
    report = described_class.reconcile(before, after)

    expect(report[:equal]).to be(true), -> { JSON.pretty_generate(report) }
    expect(report[:selected_body][:equal]).to be(true)
    expect(report[:signature_footer][:equal]).to be(true)
    expect(report[:added]).to be_empty
    expect(report[:missing]).to be_empty
    expect(report[:changed]).to be_empty
  end

  it 'reports item and signature drift instead of silently collapsing different reads' do
    before = described_class.build(Mail.new(contract_email), locale: 'zh-CN')
    after_hash = Marshal.load(Marshal.dump(before))
    after_hash[:selected_body][:text] = "#{after_hash[:selected_body][:text]}\nChanged footer comparison."
    after_hash[:signature_footer][:footer_note] = 'different note'

    report = described_class.reconcile(before, after_hash)
    expect(report[:equal]).to be(false)
    expect(report[:selected_body][:differences].map { |d| d[:field] }).to include(:text)
    expect(report[:signature_footer][:differences].map { |d| d[:field] }).to include(:footer_note)
  end
end
