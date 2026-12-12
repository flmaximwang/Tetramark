"""``tm box`` commands (spec §6)."""

from __future__ import annotations

import typer
from rich.console import Console

from tetramark.cli.form_commands import run_add_form_command
from tetramark.cli.list_columns import resolve_list_columns, resolve_list_sort
from tetramark.cli.messages import box_add_message
from tetramark.cli.notes import (
    APPEND_HELP,
    CLEAR_HELP,
    TEXT_HELP,
    run_note_command,
)
from tetramark.cli.objects_common import emit_write
from tetramark.cli.options import group, json_output, resolve_ledger, write_command
from tetramark.cli.output import (
    emit_payload,
    emit_read,
    output_format,
    short_uuid_columns_for,
    sort_rows,
)
from tetramark.ops.render import box_csv_rows, render_box
from tetramark.schema.ddl import CORE_COLUMNS

box_app = group("Boxes: containers with a geometry; they nest inside each other.")

#: Default columns of ``tm box list``; unchanged when neither column flag is
#: passed.
BOX_LIST_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "kind",
    "path",
    "occupied",
    "capacity",
    "notes",
)

#: List-row columns that are not kind fields but may still be shown.
BOX_LIST_COMPANION_COLUMNS: frozenset[str] = frozenset(
    {
        "object",
        "path",
        "occupied",
        "capacity",
        "aliases",
        "alias_list",
    }
)

#: Non-kind columns of ``tm box list`` whose values sort numerically.
BOX_LIST_NUMERIC_COLUMNS: frozenset[str] = frozenset({"occupied", "capacity"})


@box_app.command("add")
@write_command
def add_box_command(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="Box kind (e.g. grid8x12, rack, shelf)."),
    name: str = typer.Argument(..., help="Unique human box name (e.g. WFL-08-01)."),
    parent: str | None = typer.Option(
        None,
        "--in",
        "-i",
        help="Parent box name/id/alias to nest this box in (not a grid box).",
    ),
    slot: str | None = typer.Option(
        None, "--slot", "-s", help="Slot in the parent box (slotted parents only)."
    ),
    notes: str | None = typer.Option(None, "--notes", help="Free-text notes."),
    values: list[str] = typer.Option(
        [], "--set", help="Field value as field=value; repeat for more fields."
    ),
    explicit_id: str | None = typer.Option(
        None, "--id", help="Explicit box id (UUID; back-filling/migration)."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the created box as JSON."),
) -> None:
    """Create a box and materialise its slots from the kind geometry."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.boxes.add(
            kind,
            name,
            values=values,
            parent=parent,
            slot=slot,
            notes=notes,
            id=explicit_id,
        )
        emit_write(
            ledger,
            result,
            box_add_message(result),
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@box_app.command("add-form")
def add_box_form_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the created box as JSON."),
) -> None:
    """Interactively create a box (for people; agents use 'add')."""
    run_add_form_command(ctx, "box", as_json=as_json)


@box_app.command("show")
def show_box_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Box name, id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Show a box as a grid/list (or its JSON shape)."""
    ledger = resolve_ledger(ctx)
    try:
        view = ledger.boxes.show(ref)
        fmt = output_format(ctx, as_json)
        if fmt == "json":
            emit_payload(view, fmt=fmt)
        elif fmt == "csv":
            emit_read(
                box_csv_rows(view),
                fmt="csv",
                columns=["slot", "row", "col", "occupants"],
            )
        else:
            Console().print(render_box(view))
    finally:
        ledger.close()


@box_app.command("list")
def list_boxes_command(
    ctx: typer.Context,
    kind: str | None = typer.Option(None, "--kind", "-k", help="Only this box kind."),
    where: list[str] = typer.Option(
        [],
        "--where",
        "-w",
        help="Filter as 'field=value' (exact), 'field~pattern' (regex), "
        "'field!=value', 'field!~pattern' or 'field<value' / '<=' / '>' / "
        "'>='; repeat to AND filters; 'FIELD=' matches empty, 'FIELD!=' "
        "matches a value. A regex is case-sensitive; '(?i)' ignores case.",
    ),
    where_any: list[str] = typer.Option(
        [],
        "--where-any",
        help="One OR group: a row must match one of these filters, ANDed "
        "with every --where. Same syntax and operators as --where; a field "
        "may repeat here, e.g. 'resistance=kan' or 'resistance=amp'.",
    ),
    columns: list[str] = typer.Option(
        [],
        "--columns",
        help="Add columns to the default set: a core column, a kind field, "
        "`path`, `occupied`, `capacity`, `aliases` or `alias_list`; "
        "repeatable and comma-separated.",
    ),
    hide_columns: list[str] = typer.Option(
        [],
        "--hide-columns",
        help="Hide default columns; repeatable and comma-separated. At least "
        "one column stays visible.",
    ),
    sort: list[str] = typer.Option(
        [],
        "--sort",
        help="Sort rows by column(s): COLUMN, +COLUMN/COLUMN:asc, or "
        "-COLUMN/COLUMN:desc; repeatable and comma-separated.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """List boxes with their nested path, occupancy and capacity."""
    ledger = resolve_ledger(ctx)
    try:
        base_allowed = set(CORE_COLUMNS["box"]) | BOX_LIST_COMPANION_COLUMNS
        visible, customized = resolve_list_columns(
            ledger,
            object_type="box",
            kind_name=kind,
            default=BOX_LIST_COLUMNS,
            base_allowed=base_allowed,
            columns=columns,
            hide_columns=hide_columns,
        )
        sort_keys, numeric_columns = resolve_list_sort(
            ledger,
            object_type="box",
            kind_name=kind,
            default=BOX_LIST_COLUMNS,
            base_allowed=base_allowed,
            base_numeric=BOX_LIST_NUMERIC_COLUMNS,
            sort=sort,
        )
        rows = ledger.boxes.ls(kind, where=where, where_any=where_any)
        if sort_keys:
            rows = sort_rows(rows, sort_keys, numeric_columns=numeric_columns)
        emit_read(
            rows,
            fmt=output_format(ctx, as_json),
            columns=visible,
            short_uuid_columns=short_uuid_columns_for(visible),
            project_json=customized,
        )
    finally:
        ledger.close()


@box_app.command("edit")
@write_command
def edit_box_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Box name, id or alias."),
    set_values: list[str] = typer.Option(
        [], "--set", "-s", help="Field value as field=value; repeat for more fields."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed box as JSON."),
) -> None:
    """Update notes or kind fields of an existing box.

    A name changes only through `tm box rename`; a box moves only through
    `tm box move`.
    """
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.boxes.edit(ref, values=set_values)
        emit_write(
            ledger,
            result,
            f"Edited box {result['name']} ({result['kind']})",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@box_app.command("note")
@write_command
def note_box_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Box name, id or alias."),
    text: str | None = typer.Argument(None, help=TEXT_HELP),
    append: bool = typer.Option(False, "--append", help=APPEND_HELP),
    clear: bool = typer.Option(False, "--clear", help=CLEAR_HELP),
    as_json: bool = typer.Option(
        False, "--json", help="Print the changed box as JSON."
    ),
) -> None:
    """Edit one box's notes in $VISUAL/$EDITOR, append to them, or clear them.

    `tm box note REF [TEXT] [--append] [--clear]`: a bare REF opens the
    current note in the editor, `--append TEXT` appends TEXT, a bare
    `--append` opens an empty buffer and appends its result, and `--clear`
    sets the notes to NULL. TEXT is positional because this typer release
    cannot express an option with an optional value.
    """
    run_note_command(
        ctx,
        object_type="box",
        ref=ref,
        text=text,
        append=append,
        clear=clear,
        as_json=as_json,
    )


@box_app.command("move")
@write_command
def move_box_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Box name, id or alias."),
    parent: str = typer.Option(..., "--in", "-i", help="New parent box."),
    slot: str | None = typer.Option(None, "--slot", "-s", help="Slot in the parent."),
    as_json: bool = typer.Option(False, "--json", help="Print the changed box as JSON."),
) -> None:
    """Move a box inside another box (nesting must stay acyclic)."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.boxes.move(ref, parent=parent, slot=slot)
        emit_write(
            ledger,
            result,
            f"Moved box {result['name']} into {parent}",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@box_app.command("rename")
@write_command
def rename_box_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Box name, id or alias."),
    new_name: str = typer.Argument(..., help="New box name (view-safe, unique ignoring case)."),
    as_json: bool = typer.Option(False, "--json", help="Print the renamed box as JSON."),
) -> None:
    """Rename a box; the old name stays as an alias and its view follows."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.boxes.rename(ref, new_name)
        emit_write(
            ledger,
            result,
            f"Renamed box {result['old_name']} -> {result['name']} "
            f"(old name kept as alias)",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@box_app.command("purge")
@write_command
def purge_box_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Box name, id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print the purged box as JSON."),
) -> None:
    """Hard-delete an empty box, its slots and its view (explicit; contents refused)."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.boxes.purge(ref)
        emit_write(
            ledger,
            result,
            f"Purged box {result['name']} ({result['slots']} slot(s), "
            f"{result['aliases']} alias(es) removed)",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()
