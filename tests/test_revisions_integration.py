"""End-to-end tests for reading tracked changes out of a real .docx package.

The fixture `tracked-changes.docx` contains inserted/deleted/moved run content, a
whole-row insertion and a table grid (column) change. These tests pin the behaviour the
feature exists to guarantee:

* the final text, original text and historical fragments can all be reconciled;
* a moved fragment is not mistaken for final body text;
* table rows and columns expose revisions using the same editing convention;
* producing an accepted/rejected working copy never strips the source revision marks;
* two independent reads of the same file agree.
"""

from __future__ import annotations

import hashlib

import pytest

from docx import Document

from .unitutil.file import docx_path


@pytest.fixture
def document():
    return Document(docx_path("tracked-changes"))


class DescribeTrackedChangesReading:
    def it_reconciles_final_original_and_historical_text(self, document):
        paragraph = document.paragraphs[0]

        # -- legacy accessor only sees the plain leading run --
        assert paragraph.text == "Final reads: "
        # -- accept view keeps inserted + moved-to, drops deleted/moved-from --
        assert paragraph.final_text == "Final reads: brave world"
        # -- original view keeps deleted + moved-from, drops inserted/moved-to --
        assert paragraph.original_text == "Final reads: old world"
        # -- every shaded fragment is still auditable --
        assert paragraph.revision_text == "brave old worldworld"

    def it_does_not_treat_a_moved_fragment_as_plain_text(self, document):
        paragraph = document.paragraphs[0]
        types_ = [r.type.name for r in paragraph.revisions]

        assert "MOVE_FROM" in types_
        assert "MOVE_TO" in types_
        # -- the two halves of the move share a correlation id --
        move_halves = [r for r in paragraph.revisions if r.type.name.startswith("MOVE")]
        assert len({r.id for r in move_halves}) == 1

    def it_iterates_revised_paragraphs_lazily(self, document):
        revised = list(document.iter_revised_paragraphs())

        # -- finds the revised body paragraph and the revised table-cell paragraph --
        assert len(revised) == 2
        assert revised[0].final_text == "Final reads: brave world"
        assert all(p.has_revisions for p in revised)

    def it_scopes_lazy_iteration_to_a_selected_node(self, document):
        table_element = document.tables[0]._tbl

        revised = list(
            document.revision_engine.iter_revised_paragraphs_in(table_element)
        )

        # -- only the cell paragraph beneath the table is visited --
        assert len(revised) == 1
        assert revised[0].final_text == "value fresh"


class DescribeTableRevisions:
    def it_exposes_an_inserted_row_with_the_same_convention(self, document):
        rows = document.tables[0].rows

        assert rows[0].is_inserted is False
        assert rows[1].is_inserted is True
        record = rows[1].revision
        assert record is not None
        assert record.kind == "insert"
        assert record.author == "Alice"
        assert record.id == 4

    def it_exposes_a_changed_column_grid_record(self, document):
        record = document.tables[0].column_revision

        assert record is not None
        assert record.kind == "tblGridChange"
        assert record.author == "Dave"
        assert record.id == 7

    def it_reads_run_revisions_inside_a_cell(self, document):
        cell_paragraph = document.tables[0].rows[1].cells[1].paragraphs[0]

        assert cell_paragraph.final_text == "value fresh"
        assert cell_paragraph.original_text == "value stale"


class DescribeNonDestructiveWorkingCopies:
    def it_keeps_the_source_revision_marks(self, document):
        path = docx_path("tracked-changes")
        with open(path, "rb") as f:
            digest_before = hashlib.sha256(f.read()).hexdigest()

        _ = document.revision_engine.accepted_copy()
        _ = document.revision_engine.rejected_copy()

        with open(path, "rb") as f:
            digest_after = hashlib.sha256(f.read()).hexdigest()
        assert digest_before == digest_after
        # -- the in-memory original is also untouched --
        assert document.paragraphs[0].has_revisions is True

    def it_produces_an_accepted_copy_with_final_text(self, document):
        accepted = document.revision_engine.accepted_copy()

        assert accepted.paragraphs[0].text == "Final reads: brave world"
        assert accepted.paragraphs[0].has_revisions is False
        # -- accepting an inserted row keeps it, now unmarked --
        assert len(accepted.tables[0].rows) == 2
        assert all(not row.is_inserted for row in accepted.tables[0].rows)

    def it_produces_a_rejected_copy_with_original_text(self, document):
        rejected = document.revision_engine.rejected_copy()

        assert rejected.paragraphs[0].text == "Final reads: old world"
        assert rejected.paragraphs[0].has_revisions is False
        # -- rejecting an inserted row physically removes it --
        assert len(rejected.tables[0].rows) == 1

    def it_saves_a_working_copy_without_touching_the_source(
        self, document, tmp_path
    ):
        accepted = document.revision_engine.accepted_copy()
        out = tmp_path / "accepted.docx"
        accepted.save(str(out))

        reopened = Document(str(out))
        assert reopened.paragraphs[0].text == "Final reads: brave world"
        # -- source file retains every revision mark --
        source = Document(docx_path("tracked-changes"))
        assert source.paragraphs[0].has_revisions is True

    def it_gives_identical_views_on_two_independent_reads(self):
        first = Document(docx_path("tracked-changes"))
        second = Document(docx_path("tracked-changes"))

        assert [p.final_text for p in first.paragraphs] == [
            p.final_text for p in second.paragraphs
        ]
        assert [p.original_text for p in first.paragraphs] == [
            p.original_text for p in second.paragraphs
        ]
