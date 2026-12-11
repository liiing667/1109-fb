"""Step implementations for the tracked-changes (revisions) feature."""

from behave import given, then, when

from docx import Document

from helpers import test_docx

# given ===================================================


@given("a document containing tracked changes")
def given_a_document_containing_tracked_changes(context):
    context.document = Document(test_docx("rev-tracked-changes"))
    context.paragraph = context.document.paragraphs[0]


# when ====================================================


@when("I inspect its first paragraph")
def when_inspect_first_paragraph(context):
    context.paragraph = context.document.paragraphs[0]


@when("I inspect the revisions of its first paragraph")
def when_inspect_revisions_of_first_paragraph(context):
    context.revisions = list(context.document.paragraphs[0].revisions)


@when("I inspect its table")
def when_inspect_its_table(context):
    context.table = context.document.tables[0]


@when("I produce an accepted working copy")
def when_produce_accepted_working_copy(context):
    context.working_copy = context.document.revision_engine.accepted_copy()


@when("I produce a rejected working copy")
def when_produce_rejected_working_copy(context):
    context.working_copy = context.document.revision_engine.rejected_copy()


@when("I open the document a second time")
def when_open_document_a_second_time(context):
    context.second_document = Document(test_docx("rev-tracked-changes"))


# then ====================================================


@then("the legacy paragraph text excludes revision-shaded runs")
def then_legacy_text_excludes_shaded_runs(context):
    assert context.paragraph.text == "Final reads: "


@then("the final text includes inserted and moved-to content but excludes deletions")
def then_final_text_view(context):
    assert context.paragraph.final_text == "Final reads: brave world"


@then("the original text includes deleted and moved-from content but excludes insertions")
def then_original_text_view(context):
    assert context.paragraph.original_text == "Final reads: old world"


@then("the revision text lists every shaded fragment in document order")
def then_revision_text_view(context):
    assert context.paragraph.revision_text == "brave old worldworld"


@then("the move-from and move-to revisions share the same revision id")
def then_move_halves_share_id(context):
    moves = [r for r in context.revisions if r.type.name.startswith("MOVE")]
    assert len(moves) == 2
    assert len({r.id for r in moves}) == 1


@then("one revision is a deletion-side move and the other is an insertion-side move")
def then_move_halves_are_opposite_kinds(context):
    moves = [r for r in context.revisions if r.type.name.startswith("MOVE")]
    assert sorted(r.is_deletion for r in moves) == [False, True]


@then("the inserted row reports an insertion revision with author and id")
def then_inserted_row_revision(context):
    row = context.table.rows[1]
    assert row.is_inserted is True
    assert row.revision.kind == "insert"
    assert row.revision.author == "Alice"
    assert row.revision.id == 4


@then("the changed column reports a grid-change revision with author and id")
def then_changed_column_revision(context):
    record = context.table.column_revision
    assert record.kind == "tblGridChange"
    assert record.author == "Dave"
    assert record.id == 7


@then("a cell containing run revisions exposes final and original text")
def then_cell_run_revision_text(context):
    cell_paragraph = context.table.rows[1].cells[1].paragraphs[0]
    assert cell_paragraph.final_text == "value fresh"
    assert cell_paragraph.original_text == "value stale"


@then("the working-copy paragraph text equals the final text")
def then_working_copy_has_final_text(context):
    assert context.working_copy.paragraphs[0].text == "Final reads: brave world"


@then("the working-copy paragraph text equals the original text")
def then_working_copy_has_original_text(context):
    assert context.working_copy.paragraphs[0].text == "Final reads: old world"


@then("the working copy contains no revision marks")
def then_working_copy_has_no_marks(context):
    assert all(not p.has_revisions for p in context.working_copy.paragraphs)


@then("the source document still retains its revision marks")
def then_source_retains_marks(context):
    assert context.document.paragraphs[0].has_revisions is True


@then("the inserted table row is removed from the working copy")
def then_inserted_row_removed_from_working_copy(context):
    assert len(context.working_copy.tables[0].rows) == 1


@then("the final and original text views are identical across both reads")
def then_two_reads_agree(context):
    first = [p.final_text for p in context.document.paragraphs]
    second = [p.final_text for p in context.second_document.paragraphs]
    assert first == second
    first_orig = [p.original_text for p in context.document.paragraphs]
    second_orig = [p.original_text for p in context.second_document.paragraphs]
    assert first_orig == second_orig
