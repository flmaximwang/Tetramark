"""``tm find``: search ids, aliases, names, kind fields and aliquot event
messages, and filter the hits with ``--where`` / ``--where-any`` (spec §6)."""

from __future__ import annotations

import typer

from tetramark.cli.options import resolve_ledger
from tetramark.cli.output import (
    emit_read,
    output_format,
    resolve_columns,
    short_uuid_columns_for,
)
from tetramark.errors import LedgerError
from tetramark.ops.find import find_allowed_columns

__all__ = ["find_command"]

#: Columns shown by the table/CSV forms; JSON keeps every field (score too).
FIND_COLUMNS = ["rank", "object", "kind", "id", "summary", "location", "match"]


def find_command(
    ctx: typer.Context,
    query: str | None = typer.Argument(
        None, help="Object id, alias, name, notes, event message, or text to search for."
    ),
    regex: bool = typer.Option(
        False,
        "--regex",
        "-E",
        help="Treat QUERY as a regular expression (case-insensitive).",
    ),
    where: list[str] = typer.Option(
        [],
        "--where",
        "-w",
        help="Filter as 'field=value' (exact), 'field~pattern' (regex), "
        "'field!=value', 'field!~pattern' or 'field<value' / '<=' / '>' / "
        "'>='; repeat to AND filters; 'FIELD=' matches empty, 'FIELD!=' "
        "matches a value. Applies to entity/stock/box kinds and to aliquots, "
        "which take their core columns (id, stock_id, seq, box_id, slot, "
        "quantity, unit, label, created_at, stock_notes, status); a type that "
        "cannot express a field is skipped. With no QUERY all matching objects "
        "are listed.",
    ),
    where_any: list[str] = typer.Option(
        [],
        "--where-any",
        help="One OR group: a hit must match one of these filters, ANDed "
        "with every --where. Same syntax, operators and participating types "
        "as --where; a field may repeat here, e.g. 'resistance=kan' or "
        "'resistance=amp'. With no QUERY all matching objects are listed.",
    ),
    with_rewrite: bool = typer.Option(
        False,
        "--with-rewrite",
        help="Also try the ledger's find.rewrites rules, in addition to QUERY "
        "(literal queries only; original hits rank first).",
    ),
    available_only: bool = typer.Option(
        False,
        "--available-only",
        help="Keep only what is on the shelf: in-stock aliquots, stocks and "
        "entities with at least one in-stock aliquot. Boxes are containers "
        "and are always kept.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
    columns: list[str] = typer.Option(
        [],
        "--columns",
        help="Extra columns to show, comma-separated; repeatable. Adds the "
        "field to the default columns (a field the hit's type or kind lacks "
        "stays blank); the extra fields cost one more batched read.",
    ),
    hide_columns: list[str] = typer.Option(
        [],
        "--hide-columns",
        help="Columns to drop from the default set, comma-separated; "
        "repeatable.",
    ),
) -> None:
    """Find objects by id, alias, name, event message, kind text or filters."""
    text = "" if query is None else str(query).strip()
    ledger = resolve_ledger(ctx)
    try:
        # Resolve the visible columns against the opened ledger first, so a
        # typo fails before the search runs (exit 2, not an empty result).
        visible, customized = resolve_columns(
            FIND_COLUMNS,
            columns=columns,
            hide_columns=hide_columns,
            allowed=find_allowed_columns(ledger),
        )
        results = ledger.find(
            query,
            regex=regex,
            where=where,
            where_any=where_any,
            with_rewrite=with_rewrite,
            available_only=available_only,
            extra_columns=visible,
        )
        # A miss names the rewrites that were tried; ``-E`` and a filter-only
        # listing never rewrite, and a failed rewrite is still worth reporting.
        tried = (
            ledger.config.find.rewrites_for(text) if text and not regex else []
        )
    finally:
        ledger.close()
    if not results:
        if text:
            message = f"no match for {text!r}"
            if tried:
                listed = ", ".join(
                    f"{rewrite.query!r} via {rewrite.rule}" for rewrite in tried
                )
                message = f"{message} (also tried: {listed})"
            raise LedgerError(message)
        if where_any:
            raise LedgerError(
                "no objects match the --where/--where-any filters"
            )
        raise LedgerError("no objects match the --where filters")
    if not with_rewrite and not regex:
        # The default fallback only runs when the query itself had no hits, so
        # an annotated first row is exactly the case the stderr hint explains.
        applied = results[0].get("rewrite")
        if isinstance(applied, dict):
            typer.echo(
                f"no match for {text!r}; showing matches for "
                f"{applied['query']!r} (rule {applied['rule']!r})",
                err=True,
            )
    emit_read(
        results,
        fmt=output_format(ctx, as_json),
        columns=visible,
        short_uuid_columns=short_uuid_columns_for(visible),
        project_json=customized,
    )
