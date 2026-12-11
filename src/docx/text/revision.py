"""Proxy types for tracked changes (revisions).

A *revision* is an edit Word has recorded but not yet committed. Reading a document
with outstanding revisions requires keeping three distinct views of the text straight:

* the **final** text -- what the document says once every revision is accepted;
* the **original** text -- what it said before any of the outstanding edits; and
* the **revision evidence** -- the inserted and deleted fragments, together with who
  made the change, when, and where it sits in the tree.

The ordinary ``paragraph.text`` accessor only sees runs that are direct children of
the paragraph, so a fragment that has been *moved* into a ``<w:moveFrom>``/
``<w:moveTo>`` wrapper or a run shaded by ``<w:del>`` is either missed or, if it is
treated as plain text, mistaken for final content. The objects here resolve those
wrappers explicitly.
"""

from __future__ import annotations

import datetime as dt
from typing import TYPE_CHECKING, Iterator

from docx.enum.revision import WD_REVISION_TYPE
from docx.oxml.text.revision import (
    CT_Del,
    CT_Ins,
    CT_MoveFrom,
    CT_MoveTo,
    CT_RunTrackChange,
)
from docx.shared import Parented

if TYPE_CHECKING:
    import docx.types as t
    from docx.oxml.text.paragraph import CT_P

# -- maps a run-level revision element tag-name to its public enumeration member ----
_RUN_REVISION_TYPE = {
    "w:ins": WD_REVISION_TYPE.INSERT,
    "w:del": WD_REVISION_TYPE.DELETE,
    "w:moveFrom": WD_REVISION_TYPE.MOVE_FROM,
    "w:moveTo": WD_REVISION_TYPE.MOVE_TO,
}


class Revision(Parented):
    """A single outstanding tracked change.

    This wraps a run-level revision element (``<w:ins>``, ``<w:del>``,
    ``<w:moveFrom>`` or ``<w:moveTo>``). Formatting-only revisions recorded inside
    property containers are represented by the same object but expose no shaded text.
    """

    def __init__(self, element: CT_RunTrackChange, parent: t.ProvidesXmlPart):
        super().__init__(parent)
        self._element = self._el = element

    def __repr__(self) -> str:
        return (
            f"Revision(type={self.type.name!r}, text={self.text!r}, "
            f"author={self.author!r})"
        )

    @property
    def author(self) -> str | None:
        """The ``w:author`` attribute, or |None| if the revision has no author."""
        return self._el.author

    @property
    def date(self) -> dt.datetime | None:
        """The ``w:date`` attribute as a timezone-aware datetime, or |None|."""
        return self._el.date

    @property
    def id(self) -> int | None:
        """The integer ``w:id`` that correlates the halves of a move, or |None|."""
        return self._el.id

    @property
    def text(self) -> str:
        """The text shaded by this revision.

        For an insertion/move-to this is the added text. For a deletion/move-from this
        is the removed text, read from the ``<w:delText>`` elements so a deleted
        fragment is never confused with final body text.
        """
        return self._el.revision_text

    @property
    def type(self) -> WD_REVISION_TYPE:
        """Member of :class:`WD_REVISION_TYPE` identifying the kind of revision."""
        return _RUN_REVISION_TYPE[self._el.tag_local_name]

    @property
    def is_insertion(self) -> bool:
        """|True| for content that appears in the final view (insert/move-to)."""
        return isinstance(self._el, (CT_Ins, CT_MoveTo))

    @property
    def is_deletion(self) -> bool:
        """|True| for content that appears only in the original view (del/move-from)."""
        return isinstance(self._el, (CT_Del, CT_MoveFrom))

    def accept(self) -> None:
        """Commit this revision on the underlying XML tree.

        An insertion is *unwrapped* (its runs are kept, the wrapper removed); a
        deletion is removed altogether (wrapper and its runs).
        """
        _accept_run_revision(self._el)

    def reject(self) -> None:
        """Undo this revision on the underlying XML tree.

        A deletion is unwrapped (its runs restored as ordinary runs, with their
        ``<w:delText>`` turned back into ``<w:t>``); an insertion is removed
        altogether.
        """
        _reject_run_revision(self._el)


class Revisions(Parented):
    """The sequence of run-level revisions within a paragraph, in document order."""

    def __init__(self, p: CT_P, parent: t.ProvidesXmlPart):
        super().__init__(parent)
        self._p = p

    def __iter__(self) -> Iterator[Revision]:
        for el in self._p.revision_elements:
            yield Revision(el, self._parent)

    def __len__(self) -> int:
        return len(self._p.revision_elements)

    def __getitem__(self, index: int) -> Revision:
        return Revision(self._p.revision_elements[index], self._parent)

    @property
    def has_revisions(self) -> bool:
        """|True| when the paragraph contains at least one run-level revision."""
        return bool(self._p.revision_elements)

    def accept_all(self) -> None:
        """Accept every revision in the paragraph, leaving the final text."""
        for el in list(self._p.revision_elements):
            _accept_run_revision(el)

    def reject_all(self) -> None:
        """Reject every revision in the paragraph, restoring the original text."""
        for el in list(self._p.revision_elements):
            _reject_run_revision(el)


class RevisionRecord(Parented):
    """A metadata-only revision record (e.g. a table-row insert/delete mark).

    Structural edits such as inserting or deleting a whole table row do not shade run
    text; instead they place an empty ``<w:ins>``/``<w:del>`` element inside the row's
    ``<w:trPr>`` carrying the author, date and revision id. This object exposes that
    record using the same editing convention as a content :class:`Revision`.
    """

    def __init__(self, element: CT_RunTrackChange, parent: t.ProvidesXmlPart):
        super().__init__(parent)
        self._element = self._el = element

    def __repr__(self) -> str:
        return (
            f"RevisionRecord(tag={self._el.tag_local_name!r}, author={self.author!r}, "
            f"date={self.date!r})"
        )

    @property
    def author(self) -> str | None:
        """The ``w:author`` attribute, or |None| if absent."""
        return self._el.author

    @property
    def date(self) -> dt.datetime | None:
        """The ``w:date`` attribute as a datetime, or |None| if absent."""
        return self._el.date

    @property
    def id(self) -> int | None:
        """The integer ``w:id`` of the record, or |None|."""
        return self._el.id

    @property
    def kind(self) -> str:
        """The local kind of the structural record.

        ``"insert"`` for an inserted structure, ``"delete"`` for a deleted one, and
        the element's local name (e.g. ``"tblGridChange"``) for a formatting or
        grid change record.
        """
        tag = self._el.tag_local_name
        if tag == "w:ins":
            return "insert"
        if tag == "w:del":
            return "delete"
        return tag.split(":", 1)[1]


# ------------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------------


def _accept_run_revision(el: CT_RunTrackChange) -> None:
    """Accept a single run-level revision element in place."""
    if isinstance(el, (CT_Del, CT_MoveFrom)):
        # -- deleted/moved-away content disappears --
        el.getparent().remove(el)
    else:
        # -- inserted/moved-here content stays; the wrapper is shed --
        _unwrap(el)


def _reject_run_revision(el: CT_RunTrackChange) -> None:
    """Reject a single run-level revision element in place."""
    if isinstance(el, (CT_Ins, CT_MoveTo)):
        # -- the inserted content never happened --
        el.getparent().remove(el)
    else:
        # -- restore deleted/moved-away runs as ordinary runs --
        _restore_deleted_runs(el)
        _unwrap(el)


def _unwrap(el: CT_RunTrackChange) -> None:
    """Replace `el` with its child elements, preserving document order."""
    parent = el.getparent()
    index = list(parent).index(el)
    for child in list(el):
        parent.insert(index, child)
        index += 1
    parent.remove(el)


def _restore_deleted_runs(el: CT_RunTrackChange) -> None:
    """Turn each `<w:delText>` inside the wrapper back into a live `<w:t>`."""
    from docx.oxml.ns import qn
    from docx.oxml.parser import OxmlElement

    for del_text in el.xpath(".//w:delText"):
        t_el = OxmlElement("w:t")
        # -- preserve significant whitespace the same way a normal run does --
        if del_text.get(qn("xml:space")) is not None:
            t_el.set(qn("xml:space"), del_text.get(qn("xml:space")))
        t_el.text = del_text.text
        del_text.getparent().replace(del_text, t_el)
