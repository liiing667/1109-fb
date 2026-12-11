"""Enumerations related to tracked changes (revisions)."""

from __future__ import annotations

import enum


class WD_REVISION_TYPE(enum.Enum):
    """The kind of an outstanding (not yet accepted or rejected) revision.

    Word represents an edit made while change-tracking is switched on as a revision
    element in the XML. The revision type identifies what that element means.
    """

    INSERT = "insert"
    """Run content wrapped in a `<w:ins>` element."""

    DELETE = "delete"
    """Run content wrapped in a `<w:del>` element."""

    MOVE_FROM = "moveFrom"
    """Source location of moved content, a `<w:moveFrom>` element."""

    MOVE_TO = "moveTo"
    """Destination location of moved content, a `<w:moveTo>` element."""

    PARA_FORMAT = "pPrChange"
    """A paragraph-formatting change recorded in a `<w:pPrChange>` element."""

    RUN_FORMAT = "rPrChange"
    """A run-formatting change recorded in a `<w:rPrChange>` element."""

    TABLE_FORMAT = "tblPrChange"
    """A table-property change recorded in a `<w:tblPrChange>` element."""

    ROW_FORMAT = "trPrChange"
    """A table-row property change recorded in a `<w:trPrChange>` element."""

    CELL_FORMAT = "tcPrChange"
    """A table-cell property change recorded in a `<w:tcPrChange>` element."""

    GRID_CHANGE = "tblGridChange"
    """A table grid/column change recorded in a `<w:tblGridChange>` element."""

    ROW_INSERT = "rowInsert"
    """A table row marked inserted by a `<w:ins>` in its `<w:trPr>`."""

    ROW_DELETE = "rowDelete"
    """A table row marked deleted by a `<w:del>` in its `<w:trPr>`."""
