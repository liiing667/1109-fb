# pyright: reportPrivateUsage=false

"""Custom element classes related to paragraphs (CT_P)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, List, cast

from docx.oxml.ns import qn
from docx.oxml.parser import OxmlElement
from docx.oxml.xmlchemy import BaseOxmlElement, ZeroOrMore, ZeroOrOne

if TYPE_CHECKING:
    from docx.enum.text import WD_PARAGRAPH_ALIGNMENT
    from docx.oxml.section import CT_SectPr
    from docx.oxml.text.hyperlink import CT_Hyperlink
    from docx.oxml.text.pagebreak import CT_LastRenderedPageBreak
    from docx.oxml.text.parfmt import CT_PPr
    from docx.oxml.text.run import CT_R


# -- run-level tracked-change wrapper tags, in the order they may appear ------------
_RUN_REVISION_TAGS = ("w:ins", "w:del", "w:moveFrom", "w:moveTo")
_RUN_REVISION_XPATH = " | ".join(f"./{tag}" for tag in _RUN_REVISION_TAGS)


class CT_P(BaseOxmlElement):
    """`<w:p>` element, containing the properties and text for a paragraph."""

    add_r: Callable[[], CT_R]
    get_or_add_pPr: Callable[[], CT_PPr]
    hyperlink_lst: List[CT_Hyperlink]
    r_lst: List[CT_R]

    pPr: CT_PPr | None = ZeroOrOne("w:pPr")  # pyright: ignore[reportAssignmentType]
    hyperlink = ZeroOrMore("w:hyperlink")
    r = ZeroOrMore("w:r")

    def add_p_before(self) -> CT_P:
        """Return a new `<w:p>` element inserted directly prior to this one."""
        new_p = cast(CT_P, OxmlElement("w:p"))
        self.addprevious(new_p)
        return new_p

    @property
    def alignment(self) -> WD_PARAGRAPH_ALIGNMENT | None:
        """The value of the `<w:jc>` grandchild element or |None| if not present."""
        pPr = self.pPr
        if pPr is None:
            return None
        return pPr.jc_val

    @alignment.setter
    def alignment(self, value: WD_PARAGRAPH_ALIGNMENT):
        pPr = self.get_or_add_pPr()
        pPr.jc_val = value

    def clear_content(self):
        """Remove all child elements, except the `<w:pPr>` element if present."""
        for child in self.xpath("./*[not(self::w:pPr)]"):
            self.remove(child)

    @property
    def inner_content_elements(self) -> List[CT_R | CT_Hyperlink]:
        """Run and hyperlink children of the `w:p` element, in document order."""
        return self.xpath("./w:r | ./w:hyperlink")

    @property
    def revision_elements(self) -> List[BaseOxmlElement]:
        """Run-level revision wrappers (`w:ins`, `w:del`, moves) in document order.

        Only revision elements that are *direct children* of the paragraph are
        returned; nested shading (for example a run inside a hyperlink) is reached
        through those wrappers instead.
        """
        return self.xpath(_RUN_REVISION_XPATH)

    @property
    def has_revisions(self) -> bool:
        """|True| when the paragraph shades any run content with a revision mark."""
        return bool(self.xpath(_RUN_REVISION_XPATH))

    @property
    def format_revision(self) -> BaseOxmlElement | None:
        """The `w:pPrChange` record of a paragraph-format revision, or |None|.

        Run-content revisions (insert/delete/move) are exposed through
        :attr:`revision_elements`; this surfaces the separate record Word writes when
        only the paragraph *formatting* changed. The element carries the author, date
        and revision id plus the previous `w:pPr` value.
        """
        pPr = self.pPr
        return None if pPr is None else pPr.find(qn("w:pPrChange"))

    @property
    def original_text(self) -> str:
        """The paragraph text as it was *before* the outstanding revisions.

        Inserted and moved-here runs are excluded; deleted and moved-away runs are
        included, with their text read from `w:delText` elements. Plain runs and
        hyperlinks are included as usual.
        """
        leaf_xpath = (
            # -- plain content (not shaded by any revision wrapper) --
            "./w:r/w:t | ./w:r/w:tab | ./w:r/w:br | ./w:r/w:cr"
            " | ./w:hyperlink//w:t | ./w:hyperlink//w:tab"
            # -- deleted / moved-away content keeps its text in w:delText --
            " | ./w:del//w:delText | ./w:moveFrom//w:delText"
            " | ./w:del//w:tab | ./w:moveFrom//w:tab"
            " | ./w:del//w:br | ./w:moveFrom//w:br"
            " | ./w:del//w:cr | ./w:moveFrom//w:cr"
        )
        return "".join(str(e) for e in self.xpath(leaf_xpath))

    @property
    def final_text(self) -> str:
        """The paragraph text once all outstanding revisions are accepted.

        Inserted and moved-here runs are included; deleted and moved-away runs are
        excluded. Plain runs and hyperlinks are included as usual.
        """
        leaf_xpath = (
            # -- plain content --
            "./w:r/w:t | ./w:r/w:tab | ./w:r/w:br | ./w:r/w:cr"
            " | ./w:hyperlink//w:t | ./w:hyperlink//w:tab"
            # -- inserted / moved-here content --
            " | ./w:ins//w:t | ./w:moveTo//w:t"
            " | ./w:ins//w:tab | ./w:moveTo//w:tab"
            " | ./w:ins//w:br | ./w:moveTo//w:br"
            " | ./w:ins//w:cr | ./w:moveTo//w:cr"
        )
        return "".join(str(e) for e in self.xpath(leaf_xpath))

    @property
    def revision_text(self) -> str:
        """All text shaded by revision marks, in document order.

        Deleted text comes from `w:delText`; inserted text from ordinary `w:t`. This
        is the "historical fragment" view used to audit what changed.
        """
        parts: List[str] = []
        for rev in self.xpath(_RUN_REVISION_XPATH):
            parts.append(
                "".join(
                    str(e)
                    for e in rev.xpath(
                        ".//w:t | .//w:delText | .//w:tab | .//w:br | .//w:cr"
                    )
                )
            )
        return "".join(parts)

    @property
    def lastRenderedPageBreaks(self) -> List[CT_LastRenderedPageBreak]:
        """All `w:lastRenderedPageBreak` descendants of this paragraph.

        Rendered page-breaks commonly occur in a run but can also occur in a run inside
        a hyperlink. This returns both.
        """
        return self.xpath(
            "./w:r/w:lastRenderedPageBreak | ./w:hyperlink/w:r/w:lastRenderedPageBreak"
        )

    def set_sectPr(self, sectPr: CT_SectPr):
        """Unconditionally replace or add `sectPr` as grandchild in correct sequence."""
        pPr = self.get_or_add_pPr()
        pPr._remove_sectPr()
        pPr._insert_sectPr(sectPr)

    @property
    def style(self) -> str | None:
        """String contained in `w:val` attribute of `./w:pPr/w:pStyle` grandchild.

        |None| if not present.
        """
        pPr = self.pPr
        if pPr is None:
            return None
        return pPr.style

    @style.setter
    def style(self, style: str | None):
        pPr = self.get_or_add_pPr()
        pPr.style = style

    @property
    def text(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        """The textual content of this paragraph.

        Inner-content child elements like `w:r` and `w:hyperlink` are translated to
        their text equivalent.
        """
        return "".join(e.text for e in self.xpath("w:r | w:hyperlink"))

    def all_run_elements(self) -> List[CT_R]:
        """Every `w:r` in the paragraph, including those shaded by revision marks.

        Runs are returned in document order regardless of whether they sit directly in
        the paragraph, inside a hyperlink, or inside an insertion/deletion/move
        wrapper. This supports node-position reconciliation across two reads.
        """
        return self.xpath(".//w:r")

    def _insert_pPr(self, pPr: CT_PPr) -> CT_PPr:
        self.insert(0, pPr)
        return pPr
