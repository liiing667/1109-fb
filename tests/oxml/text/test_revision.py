"""Test suite for the docx.oxml.text.revision module."""

from typing import cast

import pytest

from docx.oxml.text.revision import CT_Del, CT_Ins, CT_MoveFrom, CT_MoveTo

from ...unitutil.cxml import element


class DescribeRevisionTypeEnum:
    def it_maps_each_revision_kind_to_a_stable_value(self):
        from docx.enum.revision import WD_REVISION_TYPE

        assert WD_REVISION_TYPE.INSERT.value == "insert"
        assert WD_REVISION_TYPE.DELETE.value == "delete"
        assert WD_REVISION_TYPE.MOVE_FROM.value == "moveFrom"
        assert WD_REVISION_TYPE.MOVE_TO.value == "moveTo"
        assert WD_REVISION_TYPE.GRID_CHANGE.value == "tblGridChange"
        assert WD_REVISION_TYPE.ROW_INSERT.value == "rowInsert"


class DescribeCT_RunTrackChange:
    """Unit-test suite for the run-level tracked-change elements."""

    def it_reads_insertion_text_from_ordinary_runs(self):
        ins = cast(
            CT_Ins,
            element(
                "w:ins{w:id=1,w:author=Alice,w:date=2026-01-01T00:00:00Z}/"
                '(w:r/w:t"brave ",w:r/w:t"world")'
            ),
        )

        assert ins.revision_text == "brave world"
        assert ins.id == 1
        assert ins.author == "Alice"
        assert str(ins.date) == "2026-01-01 00:00:00+00:00"
        assert ins.tag_local_name == "w:ins"

    def it_reads_deletion_text_from_delText_not_t(self):
        # -- a deleted run keeps its removed text in w:delText --
        deletion = cast(
            CT_Del,
            element('w:del{w:id=2}/w:r/w:delText"old "'),
        )

        assert deletion.revision_text == "old "
        assert deletion.tag_local_name == "w:del"

    def it_distinguishes_move_halves_by_type(self):
        move_from = cast(CT_MoveFrom, element("w:moveFrom/w:r/w:delText\"world\""))
        move_to = cast(CT_MoveTo, element("w:moveTo/w:r/w:t\"world\""))

        assert move_from.revision_text == "world"
        assert move_from.tag_local_name == "w:moveFrom"
        assert move_to.revision_text == "world"
        assert move_to.tag_local_name == "w:moveTo"

    def it_returns_none_for_absent_metadata(self):
        ins = cast(CT_Ins, element("w:ins/w:r/w:t\"x\""))

        assert ins.author is None
        assert ins.date is None
        assert ins.id is None

    @pytest.mark.parametrize(
        ("cxml", "cls_name"),
        [
            ("w:ins", "CT_Ins"),
            ("w:del", "CT_Del"),
            ("w:moveFrom", "CT_MoveFrom"),
            ("w:moveTo", "CT_MoveTo"),
        ],
    )
    def it_maps_registered_tags_to_their_classes(self, cxml: str, cls_name: str):
        import docx.oxml  # noqa: F401 -- ensure element classes are registered

        el = element(cxml)

        assert type(el).__name__ == cls_name
