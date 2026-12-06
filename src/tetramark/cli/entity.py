"""``tm entity`` commands (spec §6)."""

from __future__ import annotations

import typer

from tetramark.cli.form_commands import run_add_form_command
from tetramark.cli.list_columns import resolve_list_columns, resolve_list_sort
from tetramark.cli.messages import entity_add_message
from tetramark.cli.notes import (
    APPEND_HELP,
    CLEAR_HELP,
    TEXT_HELP,
    run_note_command,
)
from tetramark.cli.objects_common import emit_write
from tetramark.cli.options import group, json_output, resolve_ledger, write_command
from tetramark.cli.output import (
    emit_read,
    output_format,
    short_uuid_columns_for,
    sort_rows,
)
from tetramark.schema.ddl import CORE_COLUMNS

entity_app = group("Entities: the abstract thing a stock is a batch of.")

#: Default columns of ``tm entity list``; unchanged when neither column flag is
#: passed.
ENTITY_LIST_COLUMNS: tuple[str, ...] = (
    "id",
    "kind",
    "name",
    "stocks_available",
    "aliquots_in_stock",
    "notes",
)

#: List-row columns that are not kind fields but may still be shown.
ENTITY_LIST_COMPANION_COLUMNS: frozenset[str] = frozenset(
    {"object", "stocks_available", "aliquots_in_stock", "aliases", "alias_list"}
)

#: Non-kind columns of ``tm entity list`` whose values sort numerically.
ENTITY_LIST_NUMERIC_COLUMNS: frozenset[str] = frozenset(
    {"stocks_available", "aliquots_in_stock"}
)


@entity_app.command("add")
@write_command
def add_entity_command(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="Entity kind (e.g. plasmid, item)."),
    set_values: list[str] = typer.Option(
        [], "--set", "-s", help="Field value as field=value; repeat for more fields."
    ),
    name: str | None = typer.Option(
        None, "--name", "-n", help="Entity name (also fills a kind's name field)."
    ),
    alias: list[str] = typer.Option(
        [], "--alias", "-a", help="Alias for the new entity; repeat for several."
    ),
    explicit_id: str | None = typer.Option(
        None, "--id", help="Explicit entity id (back-filling/migration)."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the created object as JSON."),
) -> None:
    """Create an entity and its kind-specific row."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.entities.add(
            kind,
            values=set_values,
            name=name,
            aliases=alias,
            id=explicit_id,
        )
        emit_write(
            ledger,
            result,
            entity_add_message(result),
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@entity_app.command("add-form")
def add_entity_form_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the created entity as JSON."),
) -> None:
    """Interactively create an entity (for people; agents use 'add')."""
    run_add_form_command(ctx, "entity", as_json=as_json)


@entity_app.command("show")
def show_entity_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Entity id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Show one entity (core columns plus kind fields)."""
    ledger = resolve_ledger(ctx)
    try:
        emit_read(
            ledger.entities.show(ref), fmt=output_format(ctx, as_json)
        )
    finally:
        ledger.close()


@entity_app.command("list")
def list_entities_command(
    ctx: typer.Context,
    kind: str | None = typer.Argument(None, help="Only this entity kind."),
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
    available_only: bool = typer.Option(
        False,
        "--available-only",
        help="Only entities with at least one aliquot in stock.",
    ),
    columns: list[str] = typer.Option(
        [],
        "--columns",
        help="Add columns to the default set: a core column, a kind field, "
        "`aliases` or `alias_list`; repeatable and comma-separated.",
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
    """List entities: every entity by default; --available-only keeps the ones
    with at least one aliquot in stock.  Optionally one kind and/or filtered.
    """
    ledger = resolve_ledger(ctx)
    try:
        base_allowed = set(CORE_COLUMNS["entity"]) | ENTITY_LIST_COMPANION_COLUMNS
        visible, customized = resolve_list_columns(
            ledger,
            object_type="entity",
            kind_name=kind,
            default=ENTITY_LIST_COLUMNS,
            base_allowed=base_allowed,
            columns=columns,
            hide_columns=hide_columns,
        )
        sort_keys, numeric_columns = resolve_list_sort(
            ledger,
            object_type="entity",
            kind_name=kind,
            default=ENTITY_LIST_COLUMNS,
            base_allowed=base_allowed,
            base_numeric=ENTITY_LIST_NUMERIC_COLUMNS,
            sort=sort,
        )
        rows = ledger.entities.ls(
            kind,
            where=where,
            where_any=where_any,
            available_only=available_only,
        )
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


@entity_app.command("edit")
@write_command
def edit_entity_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Entity id or alias."),
    set_values: list[str] = typer.Option(
        [], "--set", "-s", help="Field value as field=value; repeat for more fields."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed object as JSON."),
) -> None:
    """Update notes or kind fields; names change only through rename."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.entities.edit(ref, values=set_values)
        emit_write(
            ledger,
            result,
            f"Edited entity {result['kind']} {result['id']}",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@entity_app.command("note")
@write_command
def note_entity_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Entity id or alias."),
    text: str | None = typer.Argument(None, help=TEXT_HELP),
    append: bool = typer.Option(False, "--append", help=APPEND_HELP),
    clear: bool = typer.Option(False, "--clear", help=CLEAR_HELP),
    as_json: bool = typer.Option(
        False, "--json", help="Print the changed object as JSON."
    ),
) -> None:
    """Edit one entity's notes in $VISUAL/$EDITOR, append to them, or clear them.

    `tm entity note REF [TEXT] [--append] [--clear]`: a bare REF opens the
    current note in the editor, `--append TEXT` appends TEXT, a bare
    `--append` opens an empty buffer and appends its result, and `--clear`
    sets the notes to NULL. TEXT is positional because this typer release
    cannot express an option with an optional value.
    """
    run_note_command(
        ctx,
        object_type="entity",
        ref=ref,
        text=text,
        append=append,
        clear=clear,
        as_json=as_json,
    )


@entity_app.command("rename")
@write_command
def rename_entity_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Entity id or alias."),
    new_name: str = typer.Argument(..., help="New entity name."),
    as_json: bool = typer.Option(False, "--json", help="Print the renamed entity as JSON."),
) -> None:
    """Rename an entity; the old name stays as an alias."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.entities.rename(ref, new_name)
        emit_write(
            ledger,
            result,
            f"Renamed entity {result['old_name']} -> {result['name']} "
            f"(old name kept as alias)",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@entity_app.command("purge")
@write_command
def purge_entity_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Entity id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print the purged object as JSON."),
) -> None:
    """Hard-delete an entity added by mistake (explicit; no reference may remain)."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.entities.purge(ref)
        emit_write(
            ledger,
            result,
            f"Purged entity {result['kind']} {result['id']} "
            f"({result['aliases']} alias(es) removed)",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()
