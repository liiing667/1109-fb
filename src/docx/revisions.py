"""Document-level machinery for tracked changes.

The central guarantee here is that *reading a document never destroys its revision
evidence*. Accepting or rejecting revisions for a "working copy" is performed on an
in-memory deep copy of the document XML, so the original on-disk package -- and all of
its ``<w:ins>``/``<w:del>``/move marks -- stays auditable. Nothing is written back to
the source file unless the caller explicitly saves the derived copy somewhere new.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Iterator, List

from docx.api import Document as open_document
from docx.oxml.ns import qn
from docx.oxml.parser import OxmlElement
from docx.oxml.text.revision import CT_RunTrackChange
from docx.text.paragraph import Paragraph

if TYPE_CHECKING:
    from docx.document import Document


# -- tags of the run-level revision wrappers handled by this module ------------------
_INSERTION_TAGS = (qn("w:ins"), qn("w:moveTo"))
_DELETION_TAGS = (qn("w:del"), qn("w:moveFrom"))
_RUN_REVISION_TAGS = _INSERTION_TAGS + _DELETION_TAGS

# -- a structural row revision is a `w:ins`/`w:del` living inside a `w:trPr` ----------
_ROW_INS_TAG = qn("w:ins")
_ROW_DEL_TAG = qn("w:del")


class RevisionEngine:
    """Apply or undo tracked revisions on a (possibly cloned) document tree."""

    def __init__(self, document: Document):
        self._document = document

    # -- queries ---------------------------------------------------------------

    def iter_revised_paragraphs(self) -> Iterator[Paragraph]:
        """Yield each paragraph that currently shades run content with a revision.

        Iteration is lazy: paragraphs are visited one at a time, so callers that only
        need a window of a large document pay for that window rather than the whole
        file.
        """
        yield from self._iter_revised_paragraphs(self._document._element)

    def iter_revised_paragraphs_in(self, element) -> Iterator[Paragraph]:
        """Lazily yield revised paragraphs beneath an arbitrary XML node.

        Scoping the traversal to a selected node (for example a particular table or
        cell) means memory and extra processing for a large document are bounded by
        that node rather than the whole file.
        """
        yield from self._iter_revised_paragraphs(element)

    def _iter_revised_paragraphs(self, root) -> Iterator[Paragraph]:
        # -- find paragraph elements beneath the node, including those nested in
        # -- tables/cells, then wrap only the ones that actually carry revisions --
        for p_el in root.iter(qn("w:p")):
            if p_el.has_revisions:
                yield Paragraph(p_el, self._document)

    @property
    def has_revisions(self) -> bool:
        """|True| when at least one paragraph in the document carries a revision."""
        return any(True for _ in self.iter_revised_paragraphs())

    # -- non-destructive working copies ----------------------------------------

    def accepted_copy(self) -> Document:
        """Return a new in-memory |Document| with every revision accepted.

        The original document's XML is deep-copied first, so its revision marks are
        untouched. The returned object is not associated with any file; saving it is
        the caller's choice and never overwrites the source.
        """
        clone = self._clone_document()
        RevisionEngine(clone).accept_all()
        return clone

    def rejected_copy(self) -> Document:
        """Return a new in-memory |Document| with every revision rejected.

        As with :meth:`accepted_copy`, the source document is not modified.
        """
        clone = self._clone_document()
        RevisionEngine(clone).reject_all()
        return clone

    # -- in-place mutation (used on a clone; exposed for explicit use) ---------

    def accept_all(self) -> None:
        """Accept every run-level revision in the document tree in place."""
        for el in self._all_run_revision_elements():
            if el.tag in _DELETION_TAGS:
                el.getparent().remove(el)
            else:
                _unwrap(el)
        self._resolve_row_revisions(accept=True)

    def reject_all(self) -> None:
        """Reject every run-level revision in the document tree in place."""
        for el in self._all_run_revision_elements():
            if el.tag in _INSERTION_TAGS:
                el.getparent().remove(el)
            else:
                _restore_deleted_runs(el)
                _unwrap(el)
        self._resolve_row_revisions(accept=False)

    # -- internals -------------------------------------------------------------

    def _all_run_revision_elements(self) -> List[CT_RunTrackChange]:
        """All run-level revision wrappers anywhere in the document, depth first.

        Structural marks that sit inside a `w:trPr`/`w:tcPr` have no shaded runs and
        are handled separately, so they are excluded here by requiring the wrapper to
        have a paragraph (`w:p`) ancestor rather than a row-property ancestor.
        """
        root = self._document._element
        return [
            el
            for el in root.iter()
            if el.tag in _RUN_REVISION_TAGS
            and not _is_structural_mark(el)
        ]

    def _resolve_row_revisions(self, accept: bool) -> None:
        """Apply or undo whole-table-row insert/delete marks.

        An inserted row is kept (and its mark removed) on accept and physically
        removed on reject. A deleted row is physically removed on accept and restored
        (its mark removed) on reject.
        """
        root = self._document._element
        for tr in list(root.iter(qn("w:tr"))):
            trPr = tr.find(qn("w:trPr"))
            if trPr is None:
                continue
            ins_mark = trPr.find(_ROW_INS_TAG)
            del_mark = trPr.find(_ROW_DEL_TAG)
            if ins_mark is not None:
                if accept:
                    trPr.remove(ins_mark)
                else:
                    tr.getparent().remove(tr)
            elif del_mark is not None:
                if accept:
                    tr.getparent().remove(tr)
                else:
                    trPr.remove(del_mark)

    def _clone_document(self) -> Document:
        """Return an independent |Document| with the same on-disk content.

        The current package is serialized to an in-memory blob and re-opened, which
        yields a separate package *and* XML tree. Mutating the clone therefore cannot
        reach the original document, and saving the clone writes a distinct file. The
        source file on disk is never touched.
        """
        document = self._document
        buffer = io.BytesIO()
        document.part.package.save(buffer)
        buffer.seek(0)
        return open_document(buffer)


def _unwrap(el: CT_RunTrackChange) -> None:
    """Replace revision wrapper `el` with its children, preserving order."""
    parent = el.getparent()
    index = list(parent).index(el)
    for child in list(el):
        parent.insert(index, child)
        index += 1
    parent.remove(el)


def _restore_deleted_runs(el: CT_RunTrackChange) -> None:
    """Convert each `<w:delText>` beneath `el` back into a live `<w:t>`."""
    for del_text in list(el.iter(qn("w:delText"))):
        t_el = OxmlElement("w:t")
        if del_text.get(qn("xml:space")) is not None:
            t_el.set(qn("xml:space"), del_text.get(qn("xml:space")))
        t_el.text = del_text.text
        del_text.getparent().replace(del_text, t_el)


def _is_structural_mark(el: CT_RunTrackChange) -> bool:
    """|True| when `el` is a row/cell revision mark rather than shaded run content.

    A run-content wrapper always contains at least one run/hyperlink and lives under a
    paragraph, whereas a structural `w:ins`/`w:del` sits directly inside a `w:trPr` or
    `w:tcPr` property container.
    """
    parent = el.getparent()
    return parent is not None and parent.tag in (qn("w:trPr"), qn("w:tcPr"))
