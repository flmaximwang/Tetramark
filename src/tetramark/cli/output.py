"""Shared read-side output: table, JSON and CSV (spec §6, ticket 11).

Every ``list``/``show`` command funnels through :func:`emit_read` (or
:func:`emit_payload` for a shape that needs custom rendering).  Format selection
is uniform: a command's ``--json`` wins, then the global ``--json``, then the
global ``--format``, else the table.

Tables are rendered with ``rich`` so wide values wrap instead of breaking the
columns; JSON keeps the native shapes (lists, dicts, aliases) and CSV
stringifies only what a cell cannot hold.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import typer
from rich.cells import cell_len, chop_cells
from rich.console import Console
from rich.table import Table
from rich.text import Text

from tetramark.cli.options import GlobalOptions, echo_dry_run_sql, target_branch
from tetramark.core.ids import UuidIds
from tetramark.errors import UsageError

__all__ = [
    "FORMATS",
    "NOTES_COLUMNS",
    "SortKey",
    "UUID_COLUMNS",
    "emit_payload",
    "emit_read",
    "emit_write",
    "highlight_pattern",
    "is_uuid4",
    "json_default",
    "notes_cell",
    "output_format",
    "parse_column_names",
    "parse_sort_keys",
    "resolve_columns",
    "resolve_sort_keys",
    "short_uuid_columns_for",
    "short_uuid_ids",
    "sort_rows",
]

FORMATS: tuple[str, ...] = ("table", "json", "csv")

#: The ledger's own uuid id strategy defines what a uuid id is (36-char
#: 8-4-4-4-12, case-insensitive) — reuse it rather than keeping a second regex.
_UUID_IDS = UuidIds()

#: Shortest uuid prefix shown by :func:`short_uuid_ids` (git-style short hash).
SHORT_UUID_LENGTH = 8

#: Columns that hold object ids and get unique short-prefix rendering in table
#: mode (non-uuid ids such as datecodes, sequences and aliquot ids pass through
#: unchanged).  JSON and CSV always keep the full ids.
UUID_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "entity_id",
        "parent_stock_id",
        "source_aliquot_id",
        "stock_id",
        "box_id",
        "parent_box_id",
    }
)

#: Table columns that hold free-form notes and are shortened by
#: :func:`notes_cell`.  Other commands can add a notes-like column to this set
#: instead of writing a second formatter: the aliquot list's ``stock_notes``
#: (the owning stock's note) is one.
NOTES_COLUMNS: frozenset[str] = frozenset({"notes", "stock_notes"})

#: Width, in terminal cells, of the notes preview before the ellipsis.
NOTES_CELL_LENGTH = 40


# ---------------------------------------------------------------------------
# Format selection
# ---------------------------------------------------------------------------


def output_format(ctx: typer.Context, local_json: bool = False) -> str:
    """Resolve the output format for one read command."""
    options = ctx.obj
    selected: str | None = None
    if local_json:
        selected = "json"
    elif isinstance(options, GlobalOptions):
        if options.json:
            selected = "json"
        else:
            selected = options.format
    if selected is None:
        selected = "table"
    text = str(selected).lower()
    if text not in FORMATS:
        raise UsageError(
            f"invalid format {selected!r}: expected one of {', '.join(FORMATS)}"
        )
    return text


# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------


def json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    return str(value)


# ---------------------------------------------------------------------------
# Short uuid ids (table output only, like git's short hashes)
# ---------------------------------------------------------------------------


def is_uuid4(value: Any) -> bool:
    """Whether ``value`` is a canonical uuid id (8-4-4-4-12, case-insensitive).

    The shape is the ledger's uuid id strategy (:class:`~tetramark.core.ids.UuidIds`),
    so datecode, sequence and aliquot ids are never shortened.
    """
    return _UUID_IDS.validate(value)


def short_uuid_ids(
    values: Sequence[Any], *, min_length: int = SHORT_UUID_LENGTH
) -> list[Any]:
    """Shorten uuid ids to prefixes that are unique within ``values``.

    Every canonical uuid id becomes its shortest prefix of at least
    ``min_length`` characters that no other uuid id in ``values`` shares
    (compared case-insensitively); colliding prefixes grow together until they
    differ.  Non-uuid values pass through unchanged, and the result is aligned
    with ``values`` and deterministic.
    """
    uuids = [value for value in values if is_uuid4(value)]
    prefixes: dict[str, str] = {}
    for value in uuids:
        folded = value.lower()
        width = min_length
        while width < len(folded) and any(
            other.lower()[:width] == folded[:width]
            for other in uuids
            if other != value
        ):
            width += 1
        prefixes[value] = value[:width]
    return [
        prefixes[value] if isinstance(value, str) and value in prefixes else value
        for value in values
    ]


def _shorten_uuid_columns(
    rows: list[dict[str, Any]], columns: Sequence[str]
) -> None:
    """Replace uuid values in ``columns`` with unique short prefixes, in place."""
    for column in columns:
        shortened = short_uuid_ids([row.get(column) for row in rows])
        for row, value in zip(rows, shortened, strict=True):
            row[column] = value


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return ", ".join(_cell(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, default=json_default)
    return str(value)


def notes_cell(value: Any) -> str:
    """The one-line preview of a notes value used by list tables.

    The algorithm is:

    * ``None``, an empty string and a string of only blank lines all yield an
      empty cell.
    * The first non-empty line is taken (leading blank lines are skipped) and
      whitespace-stripped, so a note that starts with indentation still reads
      naturally.
    * That line is measured in terminal cells with :func:`rich.cells.cell_len`
      so CJK and Greek glyphs count their real width.  A line of exactly
      :data:`NOTES_CELL_LENGTH` cells is not cut; a longer one keeps the first
      :data:`NOTES_CELL_LENGTH` cells (never splitting a wide character or a
      combining sequence: :func:`rich.cells.chop_cells` does the cut) and gets
      a trailing ``…``.
    * If further non-empty lines follow, ``" (+N lines)"`` is appended, where
      ``N`` counts those further non-empty lines (blank lines do not count).

    Only the human table path uses this; ``--json`` and ``--format csv`` keep
    the full note.
    """
    if value is None:
        return ""
    lines = [line.strip() for line in str(value).splitlines()]
    non_empty = [line for line in lines if line]
    if not non_empty:
        return ""
    first = non_empty[0]
    if cell_len(first) > NOTES_CELL_LENGTH:
        first = chop_cells(first, NOTES_CELL_LENGTH)[0] + "…"
    extra_lines = len(non_empty) - 1
    if extra_lines:
        return f"{first} (+{extra_lines} lines)"
    return first


def _table_cell(name: str, value: Any) -> str:
    """Format one table cell: notes columns get the shared short preview."""
    if name in NOTES_COLUMNS:
        return notes_cell(value)
    return _cell(value)


def highlight_pattern(term: str, *, regex: bool = False) -> re.Pattern[str] | None:
    """Compile a case-insensitive pattern for highlighting matched spans."""
    if not term:
        return None
    source = term if regex else re.escape(term)
    try:
        return re.compile(source, re.IGNORECASE)
    except re.error:
        return None


def _should_use_color() -> bool:
    """Whether table highlights should emit ANSI escape codes."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE") == "1":
        return True
    return bool(sys.stdout.isatty())


def _matched_notes_cell(value: Any, pattern: re.Pattern[str]) -> str:
    """Like :func:`notes_cell`, but keeps a matching line/span visible."""
    if value is None:
        return ""
    preview = notes_cell(value)
    if pattern.search(preview) is not None:
        return preview
    lines = [line.strip() for line in str(value).splitlines()]
    non_empty = [line for line in lines if line]
    if not non_empty:
        return ""
    for line in non_empty:
        match = pattern.search(line)
        if match is None:
            continue
        snippet = line
        if cell_len(snippet) > NOTES_CELL_LENGTH:
            start, end = match.span()
            matched_text = snippet[start:end]
            budget = max(0, NOTES_CELL_LENGTH - cell_len(matched_text))
            prefix_budget = budget // 2
            left = snippet[:start]
            if cell_len(left) > prefix_budget:
                # Keep the tail of ``left`` that fits within ``prefix_budget``.
                trimmed_left = ""
                for ch in reversed(left):
                    if cell_len(ch + trimmed_left) > prefix_budget:
                        break
                    trimmed_left = ch + trimmed_left
                left = "…" + trimmed_left
            right_budget = max(0, NOTES_CELL_LENGTH - cell_len(left) - cell_len(matched_text))
            right = snippet[end:]
            if cell_len(right) > right_budget:
                right = chop_cells(right, right_budget)[0] + "…"
            snippet = left + matched_text + right
        extra_lines = len(non_empty) - 1
        if extra_lines:
            return f"{snippet} (+{extra_lines} lines)"
        return snippet
    return preview


def _styled_table_cell(
    name: str,
    value: Any,
    pattern: re.Pattern[str] | None,
) -> str | Text:
    """Format one table cell, highlighting every ``pattern`` match in bold red."""
    if pattern is None:
        return _table_cell(name, value)
    plain = (
        _matched_notes_cell(value, pattern)
        if name in NOTES_COLUMNS
        else _table_cell(name, value)
    )
    if not plain:
        return plain
    text = Text(plain)
    matched = False
    for match in pattern.finditer(plain):
        start, end = match.span()
        if end > start:
            text.stylize("bold red", start, end)
            matched = True
    return text if matched else plain


def _dump(payload: Any) -> None:
    typer.echo(
        json.dumps(
            payload,
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
            default=json_default,
        )
    )


# ---------------------------------------------------------------------------
# Column selection (--columns / --hide-columns)
# ---------------------------------------------------------------------------


def parse_column_names(raw: Sequence[str], *, option: str) -> list[str]:
    """Parse repeatable and/or comma-separated column names, preserving order.

    Whitespace around each name is stripped; empty entries or empty segments
    (e.g. ``""`` or ``"a,,b"``) raise :class:`UsageError`.
    """
    names: list[str] = []
    seen: set[str] = set()
    for item in raw:
        parts = str(item).split(",")
        for part in parts:
            name = part.strip()
            if not name:
                raise UsageError(f"{option}: empty column name in {item!r}")
            if name not in seen:
                seen.add(name)
                names.append(name)
    return names


def resolve_columns(
    default: Sequence[str],
    *,
    columns: Sequence[str] = (),
    hide_columns: Sequence[str] = (),
    allowed: Collection[str],
) -> tuple[list[str], bool]:
    """Resolve visible columns from ``default``, ``--columns`` and ``--hide-columns``.

    Returns ``(visible_columns, customized)``, where ``customized`` is ``True``
    when the caller supplied at least one ``--columns`` or ``--hide-columns``
    entry (used by :func:`emit_read` to project ``--json`` output).
    """
    extra = parse_column_names(columns, option="--columns")
    hidden = parse_column_names(hide_columns, option="--hide-columns")
    customized = bool(extra or hidden)
    if not customized:
        return list(default), False

    allowed_set = set(allowed) | set(default)
    unknown_extra = [name for name in extra if name not in allowed_set]
    if unknown_extra:
        raise UsageError(
            f"unknown column(s) for --columns: {', '.join(unknown_extra)}"
        )
    unknown_hidden = [name for name in hidden if name not in allowed_set]
    if unknown_hidden:
        raise UsageError(
            f"unknown column(s) for --hide-columns: {', '.join(unknown_hidden)}"
        )

    hidden_set = set(hidden)
    overlap = [name for name in extra if name in hidden_set]
    if overlap:
        raise UsageError(
            f"cannot both show and hide column(s): {', '.join(overlap)}"
        )

    visible = [name for name in default if name not in hidden_set]
    visible_set = set(visible)
    for name in extra:
        if name not in visible_set:
            visible_set.add(name)
            visible.append(name)

    if not visible:
        raise UsageError(
            "cannot hide all columns; at least one column must remain visible"
        )
    return visible, True


def short_uuid_columns_for(columns: Sequence[str]) -> tuple[str, ...]:
    """Return the subset of ``columns`` that hold object ids for table shortening."""
    return tuple(name for name in columns if name in UUID_COLUMNS)


# ---------------------------------------------------------------------------
# Row sorting (--sort)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SortKey:
    """One parsed ``--sort`` key: column name and sort direction."""

    column: str
    descending: bool = False


def parse_sort_keys(raw: Sequence[str], *, option: str = "--sort") -> list[SortKey]:
    """Parse repeatable and/or comma-separated sort keys, preserving order.

    Each entry is ``COLUMN``, ``+COLUMN``/``COLUMN:asc`` (ascending) or
    ``-COLUMN``/``COLUMN:desc`` (descending); direction suffixes are
    case-insensitive.  Empty entries, invalid directions, combining a prefix
    sign with a direction suffix, or repeating a column with conflicting
    directions all raise :class:`UsageError`.
    """
    keys: list[SortKey] = []
    seen: dict[str, bool] = {}
    conflicts: list[str] = []
    for item in raw:
        parts = str(item).split(",")
        for part in parts:
            token = part.strip()
            if not token:
                raise UsageError(f"{option}: empty sort key in {item!r}")

            prefix_dir: bool | None = None
            if token[0] in ("+", "-"):
                prefix_dir = token[0] == "-"
                body = token[1:].strip()
            else:
                body = token

            suffix_dir: bool | None = None
            if ":" in body:
                col_part, sep, dir_part = body.partition(":")
                del sep
                col_name = col_part.strip()
                direction = dir_part.strip().lower()
                if not col_name:
                    raise UsageError(f"{option}: empty column name in {token!r}")
                if direction == "asc":
                    suffix_dir = False
                elif direction == "desc":
                    suffix_dir = True
                else:
                    raise UsageError(
                        f"{option}: invalid sort direction in {token!r}; "
                        "expected 'asc' or 'desc'"
                    )
            else:
                col_name = body

            if not col_name:
                raise UsageError(f"{option}: empty column name in {token!r}")
            if prefix_dir is not None and suffix_dir is not None:
                raise UsageError(
                    f"{option}: cannot combine +/- prefix and :asc/:desc suffix "
                    f"in {token!r}"
                )

            descending = (
                prefix_dir
                if prefix_dir is not None
                else (suffix_dir if suffix_dir is not None else False)
            )
            if col_name in seen:
                if seen[col_name] != descending and col_name not in conflicts:
                    conflicts.append(col_name)
                continue
            seen[col_name] = descending
            keys.append(SortKey(column=col_name, descending=descending))

    if conflicts:
        raise UsageError(
            f"{option}: conflicting sort direction for column(s): "
            f"{', '.join(conflicts)}"
        )
    return keys


def resolve_sort_keys(
    sort: Sequence[str],
    *,
    allowed: Collection[str],
) -> list[SortKey]:
    """Parse and validate ``--sort`` keys against ``allowed`` column names."""
    keys = parse_sort_keys(sort, option="--sort")
    if not keys:
        return []
    allowed_set = set(allowed)
    unknown = [key.column for key in keys if key.column not in allowed_set]
    if unknown:
        raise UsageError(
            f"unknown column(s) for --sort: {', '.join(unknown)}"
        )
    return keys


def _is_missing_sort_value(value: Any) -> bool:
    """Whether ``value`` is absent and should sort last in either direction."""
    if value is None:
        return True
    if isinstance(value, (list, tuple)) and len(value) == 0:
        return True
    return False


def _sort_key_value(value: Any, *, numeric: bool) -> tuple[int, Any]:
    """Convert a non-missing cell value into a total-order comparison key.

    Rank 0 holds ``Decimal`` values (booleans, ints, floats, decimals, and
    numeric strings on numeric columns); rank 1 holds ``(casefold, raw)`` text
    pairs (strings and ISO dates/datetimes); rank 2 holds tuples of text pairs
    (non-empty lists such as ``aliases``); rank 3 holds JSON-dumped dicts.
    Disjoint ranks prevent ``TypeError`` when a multi-kind column mixes types.
    """
    if isinstance(value, bool):  # before int: bool is an int subclass
        return (0, Decimal(1 if value else 0))
    if isinstance(value, int):
        return (0, Decimal(value))
    if isinstance(value, Decimal):
        if value.is_finite():
            return (0, value)
        text = str(value)
        return (1, (text.casefold(), text))
    if isinstance(value, float):
        try:
            dec = Decimal(str(value))
            if dec.is_finite():
                return (0, dec)
        except InvalidOperation:
            pass
        text = str(value)
        return (1, (text.casefold(), text))
    if numeric and isinstance(value, str):
        stripped = value.strip()
        if stripped:
            try:
                dec = Decimal(stripped)
                if dec.is_finite():
                    return (0, dec)
            except InvalidOperation:
                pass
    if isinstance(value, dt.datetime):
        iso = value.isoformat(sep=" ")
        return (1, (iso.casefold(), iso))
    if isinstance(value, dt.date):
        iso = value.isoformat()
        return (1, (iso.casefold(), iso))
    if isinstance(value, (list, tuple)):
        return (2, tuple((str(item).casefold(), str(item)) for item in value))
    if isinstance(value, dict):
        dumped = json.dumps(
            value, sort_keys=True, ensure_ascii=False, default=json_default
        )
        return (3, (dumped.casefold(), dumped))
    text = str(value)
    return (1, (text.casefold(), text))


def sort_rows(
    rows: Sequence[Mapping[str, Any]],
    keys: Sequence[SortKey],
    *,
    numeric_columns: Collection[str] = (),
) -> list[dict[str, Any]]:
    """Return a stably sorted copy of ``rows`` according to ``keys``.

    Missing values (``None`` and empty lists) always sort last, in both
    ascending and descending order.  Ties preserve the input order (each
    listing's default database ordering).
    """
    result = [dict(row) for row in rows]
    if not keys or len(result) <= 1:
        return result
    numeric_set = set(numeric_columns)
    for key in reversed(keys):
        col = key.column
        is_numeric = col in numeric_set
        present: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        for row in result:
            value = row.get(col)
            if _is_missing_sort_value(value):
                missing.append(row)
            else:
                present.append(row)
        present.sort(
            key=lambda row, c=col, num=is_numeric: _sort_key_value(
                row.get(c), numeric=num
            ),
            reverse=key.descending,
        )
        result = present + missing
    return result


# ---------------------------------------------------------------------------
# Public emitters
# ---------------------------------------------------------------------------


def emit_payload(payload: Any, *, fmt: str) -> None:
    """Print one already-shaped payload as JSON (the only generic form)."""
    if fmt == "json":
        _dump(payload)
        return
    raise UsageError(f"format {fmt!r} is not supported for this command")


def emit_read(
    data: Any,
    *,
    fmt: str,
    columns: list[str] | None = None,
    empty: str = "(none)",
    short_uuid_columns: Sequence[str] = (),
    headers: Mapping[str, str] | None = None,
    project_json: bool = False,
    highlights: Sequence[Mapping[str, re.Pattern[str]]] | None = None,
) -> None:
    """Print one record or a list of records in the requested format.

    ``short_uuid_columns`` names list-table columns whose uuid ids are shown as
    unique short prefixes; JSON and CSV always keep the full ids (they are the
    machine formats, like git plumbing).

    ``headers`` renames a column in the human table only (``{column: header}``):
    the aliquot list shows its ``stock_notes`` column as ``*notes``, while the
    CSV and JSON keep the plain field name.  The column *value* is always read
    from the record under the column's own name.

    ``project_json`` projects each list record to ``columns`` when ``fmt ==
    "json"`` (used when ``--columns`` or ``--hide-columns`` is passed).  When
    ``False`` (the default), JSON keeps the complete record.

    ``highlights`` is an optional per-row mapping ``{column: pattern}`` used
    only in table mode to highlight matched spans in bold red when stdout
    supports color.
    """
    if fmt == "json":
        if project_json and columns is not None and not isinstance(data, dict):
            _dump(
                [
                    {name: row.get(name) for name in columns}
                    for row in data
                ]
            )
        else:
            _dump(data)
        return

    if isinstance(data, dict):
        _emit_dict(data, fmt=fmt)
        return

    rows = [dict(row) for row in data]
    if fmt == "csv":
        typer.echo(_csv(rows, columns=columns))
        return
    _shorten_uuid_columns(rows, short_uuid_columns)
    use_color = bool(highlights and any(highlights)) and _should_use_color()
    typer.echo(
        _table(
            rows,
            columns=columns,
            empty=empty,
            headers=headers,
            highlights=highlights,
        ),
        color=True if use_color else None,
    )


def emit_write(
    ledger: Any,
    result: dict[str, Any],
    message: str,
    *,
    as_json: bool,
) -> None:
    """Report a write command's result (or its SQL under ``--dry-run``)."""
    session = getattr(ledger, "last_write", None)
    if session is not None and session.dry_run:
        if as_json:
            _dump(
                {
                    "dry_run": True,
                    "branch": target_branch(ledger),
                    "sql": session.sql,
                    "result": result,
                }
            )
        else:
            echo_dry_run_sql(ledger, session.sql)
        return
    if as_json:
        _dump(result)
    else:
        typer.echo(message)


# ---------------------------------------------------------------------------
# Table / CSV helpers
# ---------------------------------------------------------------------------


def _emit_dict(data: dict[str, Any], *, fmt: str) -> None:
    if fmt == "csv":
        typer.echo(_csv([data], columns=sorted(data)))
        return
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column("field", style="bold")
    table.add_column("value")
    for key, value in data.items():
        table.add_row(str(key), _cell(value))
    Console().print(table)


def _table(
    rows: list[dict[str, Any]],
    *,
    columns: list[str] | None,
    empty: str,
    headers: Mapping[str, str] | None = None,
    highlights: Sequence[Mapping[str, re.Pattern[str]]] | None = None,
) -> str:
    if not rows:
        return empty
    names = list(columns) if columns is not None else list(rows[0])
    has_highlights = bool(highlights and any(highlights))
    use_color = has_highlights and _should_use_color()
    table = Table(box=None, show_header=True, header_style="bold", pad_edge=False)
    for name in names:
        table.add_column((headers or {}).get(name, str(name)))
    for row_index, row in enumerate(rows):
        row_hl = (
            highlights[row_index]
            if highlights and row_index < len(highlights)
            else None
        )
        table.add_row(
            *(
                _styled_table_cell(
                    name,
                    row.get(name),
                    row_hl.get(name) if row_hl else None,
                )
                for name in names
            )
        )
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        width=200,
        color_system="standard" if use_color else None,
        force_terminal=use_color,
        no_color=not use_color,
        highlight=False,
        legacy_windows=False,
        _environ={},
    )
    console.print(table)
    return buffer.getvalue().rstrip("\n")


def _csv(rows: list[dict[str, Any]], *, columns: list[str] | None = None) -> str:
    if not rows and columns is None:
        return ""
    names = list(columns) if columns is not None else list(rows[0])
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(names)
    for row in rows:
        writer.writerow([_cell(row.get(name)) for name in names])
    return buffer.getvalue().rstrip("\n")
