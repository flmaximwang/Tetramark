"""``tm find``: search ids, aliases, names, kind fields and aliquot event
messages, and filter the hits with ``--where`` / ``--where-any`` (spec §6)."""

from __future__ import annotations

import re
from typing import Any

import typer

from tetramark.cli.options import resolve_ledger
from tetramark.cli.output import (
    emit_read,
    highlight_pattern,
    output_format,
    parse_column_names,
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
    fmt = output_format(ctx, as_json)
    if fmt == "table":
        hidden_set = set(
            parse_column_names(hide_columns, option="--hide-columns")
        )
        display_rows, display_columns, highlights = _prepare_table_output(
            results,
            visible=visible,
            hidden=hidden_set,
            query=text,
            regex=regex,
        )
        emit_read(
            display_rows,
            fmt=fmt,
            columns=display_columns,
            short_uuid_columns=short_uuid_columns_for(display_columns),
            project_json=customized,
            highlights=highlights,
        )
        return
    emit_read(
        results,
        fmt=fmt,
        columns=visible,
        short_uuid_columns=short_uuid_columns_for(visible),
        project_json=customized,
    )


def _prepare_table_output(
    results: list[dict[str, Any]],
    *,
    visible: list[str],
    hidden: set[str],
    query: str,
    regex: bool,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, re.Pattern[str]]]]:
    """Auto-append matched columns and build per-row red highlight patterns."""
    display_columns = list(visible)
    visible_set = set(display_columns)
    for row in results:
        matched = row.get("matched_fields")
        if not isinstance(matched, dict):
            continue
        for col in matched:
            if col not in visible_set and col not in hidden:
                visible_set.add(col)
                display_columns.append(col)

    pattern_cache: dict[tuple[str, bool], re.Pattern[str] | None] = {}

    def _pattern(term: str, is_regex: bool) -> re.Pattern[str] | None:
        key = (term, is_regex)
        if key not in pattern_cache:
            pattern_cache[key] = highlight_pattern(term, regex=is_regex)
        return pattern_cache[key]

    display_rows: list[dict[str, Any]] = []
    highlights: list[dict[str, re.Pattern[str]]] = []
    for row in results:
        display_row = dict(row)
        row_highlights: dict[str, re.Pattern[str]] = {}
        matched = row.get("matched_fields")
        if isinstance(matched, dict):
            for col, val in matched.items():
                if col not in display_row:
                    display_row[col] = val
            applied = row.get("rewrite")
            if isinstance(applied, dict) and applied.get("query"):
                pat = _pattern(str(applied["query"]), False)
            else:
                pat = _pattern(query, regex)
            if pat is not None:
                for col in matched:
                    if col in visible_set:
                        row_highlights[col] = pat
        display_rows.append(display_row)
        highlights.append(row_highlights)
    return display_rows, display_columns, highlights
