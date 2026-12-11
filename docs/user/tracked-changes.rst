.. _tracked_changes:

Reading tracked changes (revisions)
===================================

When change-tracking is switched on, Word does not overwrite text. Instead it records
each edit as a *revision* element in the XML: an insertion (``<w:ins>``), a deletion
(``<w:del>``), or a move (``<w:moveFrom>`` / ``<w:moveTo>``). A deleted run keeps its
removed text in a ``<w:delText>`` element rather than the usual ``<w:t>``.

This matters when reading a document because the ordinary :attr:`~docx.text.paragraph.Paragraph.text`
accessor only sees runs that are direct children of the paragraph. It therefore skips
anything shaded by a revision mark, and a naive extraction that treats ``<w:del>``
content as plain text can mistake a *deleted* fragment for final body text -- most
noticeably after a fragment has been *moved*, when the same words appear in both a
``moveFrom`` and a ``moveTo`` wrapper.

python-docx keeps the three views of a revised paragraph separate.


Three text views
----------------

Given a paragraph that read ``"Hello old world"`` before ``"old "`` was deleted,
``"brave "`` was inserted, and ``"world"`` was moved::

    paragraph.text
    # 'Hello '              -- legacy view; only direct, unshaded runs

    paragraph.final_text
    # 'Hello brave world'   -- what the document says once every revision is accepted

    paragraph.original_text
    # 'Hello old world'     -- what it said before the outstanding revisions

    paragraph.revision_text
    # 'brave old worldworld' -- every shaded fragment, in document order

:attr:`~docx.text.paragraph.Paragraph.final_text` includes inserted and moved-to
content and excludes deleted and moved-away content.
:attr:`~docx.text.paragraph.Paragraph.original_text` does the reverse, reading removed
text from ``<w:delText>``. Neither mutates the document.


Inspecting the individual revisions
-----------------------------------

The :attr:`~docx.text.paragraph.Paragraph.revisions` collection yields one
:class:`~docx.text.revision.Revision` per run-level revision mark, in document order::

    for revision in paragraph.revisions:
        print(revision.type.name, repr(revision.text), revision.author, revision.date)

Each revision reports its :class:`~docx.enum.revision.WD_REVISION_TYPE` type, the
fragment it shades, its author and timestamp, and (for moves) the :attr:`Revision.id`
that correlates the ``moveFrom`` half with its ``moveTo`` half. The
:attr:`~Revision.is_insertion` and :attr:`~Revision.is_deletion` predicates tell you
which side of the edit a fragment belongs to.


Tables: rows and changed columns
--------------------------------

Structural table edits follow the same editing convention. A whole row inserted or
deleted with change-tracking on is marked inside its ``<w:trPr>`` rather than being
physically added or removed::

    row = table.rows[1]
    row.is_inserted          # True
    record = row.revision    # RevisionRecord(kind='insert', author=..., id=...)

A column that was added, removed or resized is recorded in a ``<w:tblGridChange>``
element and exposed through :attr:`~docx.table.Table.column_revision`. Run-level
revisions inside a cell are read exactly as in a body paragraph, via the cell
paragraph's ``final_text`` / ``original_text`` / ``revisions``.


Non-destructive working copies
------------------------------

Opening a document never strips its revision marks; the modification evidence stays
auditable on the source. To get a "clean" document, ask the
:class:`~docx.revisions.RevisionEngine` for an *in-memory* working copy. The current
package is serialized to a blob and re-opened, so the copy has its own package and XML
tree; saving it writes a distinct file and never overwrites the source::

    engine = document.revision_engine

    accepted = engine.accepted_copy()   # all revisions applied
    rejected = engine.rejected_copy()   # all revisions undone

    accepted.save("accepted.docx")      # source file is untouched

On accept, insertions are unwrapped (their runs kept) and deletions removed. On
reject, insertions are removed and deletions restored as ordinary runs (their
``<w:delText>`` turned back into ``<w:t>``). An inserted table row is kept on accept
and physically removed on reject; a deleted row behaves the opposite way.


Large documents and lazy traversal
-----------------------------------

:meth:`~docx.revisions.RevisionEngine.iter_revised_paragraphs` is a generator that
visits paragraphs one at a time, and
:meth:`~docx.revisions.RevisionEngine.iter_revised_paragraphs_in` scopes the same lazy
traversal to a chosen node (for example a single table or cell). Memory and extra
processing are therefore bounded by the active window or selected node rather than the
whole file.
