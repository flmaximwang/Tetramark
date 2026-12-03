"""Column selection for the object list commands (``--columns``/``--hide-columns``).

:mod:`tetramark.cli.output` owns parsing, validation and rendering
(:func:`~tetramark.cli.output.parse_column_names`,
:func:`~tetramark.cli.output.resolve_columns`,
:func:`~tetramark.cli.output.emit_read`).  The list commands add one piece on
top: the set of columns a listing may show is the kind-independent core plus
the fields of the kind(s) the listing covers, so ``--columns supplier`` is
accepted on ``tm stock list`` even when the row comes from another stock kind.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from tetramark.cli.output import resolve_columns
from tetramark.core.ledger import Ledger

__all__ = ["kind_field_names", "resolve_list_columns"]


def kind_field_names(
    ledger: Ledger, object_type: str, kind_name: str | None = None
) -> set[str]:
    """The field names of one kind, or the union of every kind of ``object_type``.

    ``kind_name`` narrows the answer to that kind only when the schema knows
    it.  An unknown kind name falls back to the union: the listing itself
    (``ledger.<object>.ls``) owns the invalid-kind error, and the column set
    must not report a different one first.
    """
    kinds = ledger.schema.kinds_for(object_type)
    if kind_name is not None and kind_name in kinds:
        return set(kinds[kind_name].fields)
    names: set[str] = set()
    for kind in kinds.values():
        names.update(kind.fields)
    return names


def resolve_list_columns(
    ledger: Ledger,
    *,
    object_type: str,
    kind_name: str | None,
    default: Sequence[str],
    base_allowed: Collection[str],
    columns: Sequence[str] = (),
    hide_columns: Sequence[str] = (),
) -> tuple[list[str], bool]:
    """Resolve a list command's ``(visible_columns, customized)`` pair.

    ``base_allowed`` is the kind-independent part (the core columns plus the
    derived/companion ones); the fields of the covered kind(s) are added here.
    """
    allowed = set(base_allowed) | kind_field_names(ledger, object_type, kind_name)
    return resolve_columns(
        default,
        columns=columns,
        hide_columns=hide_columns,
        allowed=allowed,
    )
