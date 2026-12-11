"""Test suite for tracked-change accessors on the CT_P paragraph element."""

from typing import cast

from docx.oxml.text.paragraph import CT_P

from ...unitutil.cxml import element


class DescribeCT_PRevisions:
    """Unit-test suite for the revision-aware paragraph text views."""

    def it_keeps_legacy_text_free_of_revision_shaded_runs(self):
        p = cast(
            CT_P,
            element(
                'w:p/(w:r/w:t"keep ", w:ins/w:r/w:t"add", w:del/w:r/w:delText"gone")'
            ),
        )

        # -- the historical behaviour is preserved: only direct runs count --
        assert p.text == "keep "

    def it_computes_final_text_excluding_deletions_including_insertions(self):
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:r/w:t"Hello ",'
                'w:ins/w:r/w:t"brave ",'
                'w:del/w:r/w:delText"old ",'
                'w:moveFrom/w:r/w:delText"world",'
                'w:moveTo/w:r/w:t"world"'
                ")"
            ),
        )

        assert p.final_text == "Hello brave world"

    def it_computes_original_text_including_deletions_excluding_insertions(self):
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:r/w:t"Hello ",'
                'w:ins/w:r/w:t"brave ",'
                'w:del/w:r/w:delText"old ",'
                'w:moveFrom/w:r/w:delText"world",'
                'w:moveTo/w:r/w:t"world"'
                ")"
            ),
        )

        assert p.original_text == "Hello old world"

    def it_collects_every_shaded_fragment_as_revision_text(self):
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:ins/w:r/w:t"add",'
                'w:del/w:r/w:delText"remove",'
                'w:moveTo/w:r/w:t"moved"'
                ")"
            ),
        )

        assert p.revision_text == "addremovemoved"

    def it_lists_revision_elements_in_document_order(self):
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:r/w:t"x",'
                'w:ins/w:r/w:t"a",'
                'w:del/w:r/w:delText"b",'
                'w:moveFrom/w:r/w:delText"c",'
                'w:moveTo/w:r/w:t"c"'
                ")"
            ),
        )

        assert [el.tag_local_name for el in p.revision_elements] == [
            "w:ins",
            "w:del",
            "w:moveFrom",
            "w:moveTo",
        ]
        assert p.has_revisions is True

    def it_reports_no_revisions_for_a_plain_paragraph(self):
        p = cast(CT_P, element('w:p/w:r/w:t"plain"'))

        assert p.has_revisions is False
        assert p.revision_elements == []
        assert p.final_text == "plain"
        assert p.original_text == "plain"

    def it_finds_all_runs_including_those_inside_revision_wrappers(self):
        p = cast(
            CT_P,
            element(
                "w:p/("
                'w:r/w:t"a",'
                'w:ins/w:r/w:t"b",'
                'w:del/w:r/w:delText"c"'
                ")"
            ),
        )

        assert len(p.all_run_elements()) == 3
