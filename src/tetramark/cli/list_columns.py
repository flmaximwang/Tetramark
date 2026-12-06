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

from tetramark.cli.output import SortKey, resolve_columns, resolve_sort_keys
from tetramark.core.ledger import Ledger
from tetramark.schema.model import FieldType, SqlType

__all__ = [
    "kind_field_names",
    "numeric_field_names",
    "resolve_list_columns",
    "resolve_list_sort",
]

_NUMERIC_FIELD_TYPES: frozenset[FieldType] = frozenset(
    {FieldType.int, FieldType.decimal}
)
_NUMERIC_SQL_TYPES: frozenset[SqlType] = frozenset(
    {SqlType.int, SqlType.decimal}
)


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


def numeric_field_names(
    ledger: Ledger, object_type: str, kind_name: str | None = None
) -> set[str]:
    """Kind field names whose schema type is numeric (``int`` or ``decimal``).

    Includes ``computed`` fields whose declared ``sql_type`` is numeric.  Used
    by ``--sort`` so string-encoded decimals from Dolt sort numerically rather
    than lexicographically.
    """
    kinds = ledger.schema.kinds_for(object_type)
    selected = (
        (kinds[kind_name],)
        if kind_name is not None and kind_name in kinds
        else kinds.values()
    )
    names: set[str] = set()
    for kind in selected:
        for field_name, field in kind.fields.items():
            if field.type in _NUMERIC_FIELD_TYPES or (
                field.type is FieldType.computed
                and field.sql_type in _NUMERIC_SQL_TYPES
            ):
                names.add(field_name)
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


def resolve_list_sort(
    ledger: Ledger,
    *,
    object_type: str,
    kind_name: str | None,
    default: Sequence[str],
    base_allowed: Collection[str],
    base_numeric: Collection[str] = (),
    sort: Sequence[str] = (),
) -> tuple[list[SortKey], set[str]]:
    """Resolve a list command's ``(sort_keys, numeric_columns)`` pair.

    Accepts the same column universe as :func:`resolve_list_columns` so any
    core, companion, or in-scope kind field can be sorted on even when hidden
    or not shown by default.
    """
    allowed = (
        set(base_allowed)
        | set(default)
        | kind_field_names(ledger, object_type, kind_name)
    )
    keys = resolve_sort_keys(sort, allowed=allowed)
    if not keys:
        return [], set()
    numeric = set(base_numeric) | numeric_field_names(ledger, object_type, kind_name)
    return keys, numeric
