"""Test suite for the docx.text.revision module (Revision / Revisions proxies)."""

from typing import cast

import pytest

from docx import types as t
from docx.enum.revision import WD_REVISION_TYPE
from docx.oxml.text.paragraph import CT_P
from docx.text.paragraph import Paragraph
from docx.text.revision import Revision, Revisions

from ..unitutil.cxml import element


class DescribeRevision:
    """Unit-test suite for a single content `Revision` proxy."""

    @pytest.fixture
    def paragraph(self, fake_parent: t.ProvidesStoryPart) -> Paragraph:
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:r/w:t"Hello ",'
                'w:ins{w:id=1,w:author=Alice}/w:r/w:t"brave ",'
                'w:del{w:id=2,w:author=Bob}/w:r/w:delText"old ",'
                'w:moveFrom{w:id=3}/w:r/w:delText"world",'
                'w:moveTo{w:id=3}/w:r/w:t"world"'
                ")"
            ),
        )
        return Paragraph(p, fake_parent)

    def it_exposes_type_text_author_and_id(self, paragraph: Paragraph):
        revisions = list(paragraph.revisions)

        assert [r.type for r in revisions] == [
            WD_REVISION_TYPE.INSERT,
            WD_REVISION_TYPE.DELETE,
            WD_REVISION_TYPE.MOVE_FROM,
            WD_REVISION_TYPE.MOVE_TO,
        ]
        assert [r.text for r in revisions] == ["brave ", "old ", "world", "world"]
        assert revisions[0].author == "Alice"
        assert revisions[1].author == "Bob"
        assert revisions[2].id == 3
        assert revisions[3].id == 3

    def it_classifies_insertion_and_deletion_halves(self, paragraph: Paragraph):
        revisions = list(paragraph.revisions)

        assert [r.is_insertion for r in revisions] == [True, False, False, True]
        assert [r.is_deletion for r in revisions] == [False, True, True, False]

    def it_accepts_by_unwrapping_insertions_and_dropping_deletions(
        self, paragraph: Paragraph
    ):
        paragraph.revisions.accept_all()

        # -- inserted/moved-to text remains as ordinary runs; deleted text is gone --
        assert paragraph.text == "Hello brave world"
        assert paragraph.has_revisions is False

    def it_rejects_by_dropping_insertions_and_restoring_deleted_runs(
        self, paragraph: Paragraph
    ):
        paragraph.revisions.reject_all()

        # -- deleted text comes back as live w:t; inserted text disappears --
        assert paragraph.text == "Hello old world"
        assert paragraph.has_revisions is False
        assert "delText" not in paragraph._p.xml

    def it_supports_indexed_access_and_length(self, paragraph: Paragraph):
        revisions: Revisions = paragraph.revisions

        assert len(revisions) == 4
        assert isinstance(revisions[0], Revision)


class DescribeParagraphRevisionViews:
    """Unit-test suite for the revision-aware properties on `Paragraph`."""

    def it_exposes_final_original_and_revision_text(
        self, fake_parent: t.ProvidesStoryPart
    ):
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:r/w:t"a ",'
                'w:ins/w:r/w:t"b ",'
                'w:del/w:r/w:delText"c"'
                ")"
            ),
        )
        paragraph = Paragraph(p, fake_parent)

        assert paragraph.text == "a "
        assert paragraph.final_text == "a b "
        assert paragraph.original_text == "a c"
        assert paragraph.revision_text == "b c"
        assert paragraph.has_revisions is True

    def it_exposes_a_paragraph_format_revision_record(
        self, fake_parent: t.ProvidesStoryPart
    ):
        p = cast(
            CT_P,
            element(
                "w:p/w:pPr/("
                'w:jc{w:val=center},'
                'w:pPrChange{w:id=5,w:author=Eve}/w:pPr/w:jc{w:val=left}'
                ")"
            ),
        )
        paragraph = Paragraph(p, fake_parent)

        record = paragraph.format_revision

        assert record is not None
        assert record.kind == "pPrChange"
        assert record.author == "Eve"
        assert record.id == 5

    def it_returns_none_for_format_revision_when_absent(
        self, fake_parent: t.ProvidesStoryPart
    ):
        p = cast(CT_P, element('w:p/w:r/w:t"plain"'))

        assert Paragraph(p, fake_parent).format_revision is None
