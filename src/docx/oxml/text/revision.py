"""Custom element classes related to tracked changes (revisions).

Word stores the "evidence" of an edit that has not yet been accepted or rejected in
revision elements. The two most important ones are:

``<w:ins>``
    A *run-content* insertion. Its child runs (``<w:r>``) are the text that will become
    part of the document once the revision is accepted.

``<w:del>``
    A *run-content* deletion. Its child runs hold their removed text in ``<w:delText>``
    elements instead of the usual ``<w:t>`` elements. That text disappears when the
    revision is accepted and returns when it is rejected.

``<w:moveFrom>`` and ``<w:moveTo>`` are the same shape as ``<w:del>`` and ``<w:ins>``
respectively but share a revision id so the source and destination of a *move* can be
correlated.
"""

from __future__ import annotations

import datetime as dt
from typing import List

from docx.oxml.simpletypes import ST_DateTime, ST_DecimalNumber, ST_String
from docx.oxml.text.run import CT_R
from docx.oxml.xmlchemy import BaseOxmlElement, OptionalAttribute, ZeroOrMore


class CT_RunTrackChange(BaseOxmlElement):
    """Base class for the run-level revision wrappers.

    ``<w:ins>``, ``<w:del>``, ``<w:moveFrom>`` and ``<w:moveTo>`` all share the same
    structure: revision metadata carried in attributes and zero or more runs (and
    hyperlinks) as the shaded content.
    """

    r_lst: List[CT_R]
    r = ZeroOrMore("w:r")
    hyperlink = ZeroOrMore("w:hyperlink")

    author: str | None = OptionalAttribute("w:author", ST_String)  # pyright: ignore
    date: dt.datetime | None = OptionalAttribute("w:date", ST_DateTime)  # pyright: ignore
    id: int | None = OptionalAttribute("w:id", ST_DecimalNumber)  # pyright: ignore

    @property
    def revision_text(self) -> str:
        """Text of the runs shaded by this revision.

        A deletion wrapper stores the removed text in ``<w:delText>`` elements rather
        than ``<w:t>`` elements, so subclasses override this when necessary.
        """
        return "".join(r.text for r in self.xpath("./w:r | ./w:hyperlink"))


class CT_Ins(CT_RunTrackChange):
    """`<w:ins>` element, shading run content that was inserted."""


class CT_Del(CT_RunTrackChange):
    """`<w:del>` element, shading run content that was deleted.

    Deleted runs use ``<w:delText>`` instead of ``<w:t>``, so their text is gathered
    separately.
    """

    @property
    def revision_text(self) -> str:
        """The deleted text, drawn from the `w:delText` elements of the shaded runs."""
        return "".join(
            str(e) for e in self.xpath("./w:r/w:delText | ./w:hyperlink/w:r/w:delText")
        )


class CT_MoveFrom(CT_Del):
    """`<w:moveFrom>` element, the source location of a moved run.

    Structurally identical to a deletion; the paired `<w:moveTo>` element carries the
    same revision id.
    """


class CT_MoveTo(CT_Ins):
    """`<w:moveTo>` element, the destination location of a moved run.

    Structurally identical to an insertion; the paired `<w:moveFrom>` element carries
    the same revision id.
    """


class CT_DelText(BaseOxmlElement):
    """`<w:delText>` element, containing text removed by a deletion revision.

    Behaves like `CT_Text` but gets its own class so the parser distinguishes deleted
    text from live text.
    """

    def __str__(self) -> str:
        """Text contained in this element, the empty string if it has no content."""
        return self.text or ""


# ------------------------------------------------------------------------------------
# Paragraph- and table-level revision records
#
# These record structural edits (a whole paragraph mark or table row inserted/deleted,
# or a formatting change). They carry only metadata and appear inside property
# containers like `w:pPr` and `w:trPr`.
# ------------------------------------------------------------------------------------


class CT_ParaTrackChange(BaseOxmlElement):
    """Base class for formatting/structural revision records.

    These revisions carry author/date/id metadata but no shaded runs.
    """

    author: str | None = OptionalAttribute("w:author", ST_String)  # pyright: ignore
    date: dt.datetime | None = OptionalAttribute("w:date", ST_DateTime)  # pyright: ignore
    id: int | None = OptionalAttribute("w:id", ST_DecimalNumber)  # pyright: ignore


class CT_PPrChange(CT_ParaTrackChange):
    """`<w:pPrChange>` element, record of a paragraph-format revision."""

    pPr = ZeroOrMore("w:pPr")


class CT_RPrChange(CT_ParaTrackChange):
    """`<w:rPrChange>` element, record of a run-format revision."""

    rPr = ZeroOrMore("w:rPr")


class CT_TblPrChange(CT_ParaTrackChange):
    """`<w:tblPrChange>` element, record of a table-property revision."""

    tblPr = ZeroOrMore("w:tblPr")


class CT_TrPrChange(CT_ParaTrackChange):
    """`<w:trPrChange>` element, record of a table-row property revision."""

    trPr = ZeroOrMore("w:trPr")


class CT_TcPrChange(CT_ParaTrackChange):
    """`<w:tcPrChange>` element, record of a table-cell property revision."""

    tcPr = ZeroOrMore("w:tcPr")


class CT_TblGridChange(CT_ParaTrackChange):
    """`<w:tblGridChange>` element, record of a table-grid (column) revision."""

    tblGrid = ZeroOrMore("w:tblGrid")
