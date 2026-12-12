"""``tm stock`` commands (spec §6)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from tetramark.cli.aliquot import run_add_aliquots
from tetramark.cli.form_commands import run_add_form_command
from tetramark.cli.list_columns import resolve_list_columns, resolve_list_sort
from tetramark.cli.messages import stock_add_message
from tetramark.cli.notes import (
    APPEND_HELP,
    CLEAR_HELP,
    TEXT_HELP,
    run_note_command,
)
from tetramark.cli.objects_common import emit_write
from tetramark.cli.options import (
    echo_dry_run_sql,
    group,
    json_output,
    resolve_ledger,
    write_command,
)
from tetramark.cli.output import (
    emit_read,
    output_format,
    short_uuid_columns_for,
    sort_rows,
)
from tetramark.cli.related import related_lines, without_related
from tetramark.ops.render import render_stock_aliquots
from tetramark.schema.ddl import CORE_COLUMNS, STOCK_VIEW_COLUMNS

stock_app = group("Stocks: logical batches/preparations of one entity.")

#: Default columns of ``tm stock list``; unchanged when neither column flag is
#: passed.
STOCK_LIST_COLUMNS: tuple[str, ...] = (
    "id",
    "kind",
    "entity_id",
    "entity_name",
    "aliquots_in_stock",
    "status",
    "notes",
)

#: List-row columns that are not kind fields but may still be shown.
STOCK_LIST_COMPANION_COLUMNS: frozenset[str] = frozenset(
    {"object", "aliases", "alias_list"}
)

#: Non-kind columns of ``tm stock list`` whose values sort numerically.
STOCK_LIST_NUMERIC_COLUMNS: frozenset[str] = frozenset({"aliquots_in_stock"})


@stock_app.command("add")
@write_command
def add_stock_command(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="Stock kind (e.g. bacterial, lot)."),
    entity: str = typer.Option(..., "--entity", "-e", help="Entity id or alias."),
    set_values: list[str] = typer.Option(
        [], "--set", "-s", help="Field value as field=value; repeat for more fields."
    ),
    parent: str | None = typer.Option(
        None, "--parent", help="Parent stock id or alias (lineage)."
    ),
    source_aliquot: str | None = typer.Option(
        None, "--source-aliquot", help="Aliquot id or alias used to make this stock."
    ),
    aliquots: int = typer.Option(
        1, "--aliquots", help="Number of aliquots to create (0 for none)."
    ),
    box: str | None = typer.Option(
        None, "--box", "-b", help="Box name (or id/alias) to place aliquots in."
    ),
    slot: list[str] = typer.Option(
        [], "--slot", help="Slot per aliquot, in order; repeat for several."
    ),
    quantity: str | None = typer.Option(
        None, "--quantity", "-q", help="Quantity for each new aliquot."
    ),
    unit: str | None = typer.Option(None, "--unit", "-u", help="Unit of --quantity."),
    status: str | None = typer.Option(
        None,
        "--status",
        help=(
            "Status of the new aliquots at creation: any status of the stock "
            "kind's set (creation is not a transition)."
        ),
    ),
    explicit_id: str | None = typer.Option(
        None, "--id", help="Explicit stock id (back-filling/migration)."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the created object as JSON."),
) -> None:
    """Create a stock (one aliquot by default) and optionally place it."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.stocks.add(
            kind,
            entity=entity,
            values=set_values,
            parent=parent,
            source_aliquot=source_aliquot,
            aliquots=aliquots,
            box=box,
            slots=slot,
            quantity=quantity,
            unit=unit,
            id=explicit_id,
            status=status,
        )
        emit_write(
            ledger,
            result,
            stock_add_message(result),
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@stock_app.command("add-form")
def add_stock_form_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the created stock as JSON."),
) -> None:
    """Interactively create a stock without aliquots (for people; agents use 'add').
    Add aliquots afterwards with 'tm aliquot add-form'."""
    run_add_form_command(ctx, "stock", as_json=as_json)


@stock_app.command("aliquot")
@write_command
def aliquot_stock_command(
    ctx: typer.Context,
    stock: str = typer.Argument(..., help="Stock id or alias."),
    amount: str = typer.Argument(
        ...,
        help="Quantity of each new aliquot (decimal); it comes with UNIT.",
    ),
    unit: str = typer.Argument(..., help="Unit of AMOUNT."),
    count: int | None = typer.Option(
        None,
        "--count",
        "-n",
        help="How many aliquots to add (default: 1, or the number of --id values).",
    ),
    box: str | None = typer.Option(
        None, "--box", "-b", help="Box name (or id/alias) to place aliquots in."
    ),
    slot: list[str] = typer.Option(
        [], "--slot", help="Slot per aliquot, in order; repeat for several."
    ),
    status: str | None = typer.Option(
        None,
        "--status",
        help=(
            "Status at creation: any status of the stock kind's set (creation "
            "is not a transition). Default: stored when --box is given, else "
            "pending (or the set's first in-stock status)."
        ),
    ),
    explicit_ids: list[str] = typer.Option(
        [],
        "--id",
        help="Explicit aliquot id (<stock_id>.<seq>); repeat once per aliquot.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the created objects as JSON."),
) -> None:
    """Add aliquots of AMOUNT UNIT each to an existing stock.

    `tm stock aliquot STOCK AMOUNT UNIT [opts]` is exactly
    `tm aliquot add STOCK --quantity AMOUNT --unit UNIT [opts]`: AMOUNT is the
    quantity of each new tube and --count still sets how many tubes to add.
    Both commands share one write, so the output, the Dolt commit and the exit
    codes are identical.
    """
    run_add_aliquots(
        ctx,
        stock,
        count=count,
        box=box,
        slots=slot,
        quantity=amount,
        unit=unit,
        status=status,
        ids=explicit_ids,
        as_json=as_json,
    )


@stock_app.command("show")
def show_stock_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Stock id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Show one stock, its kind fields, its related objects and its tubes.

    After the field block, plain `*` lines name the objects the id columns
    point at: the stock's entity (`kind · name`), its parent stock and its
    source aliquot, each with its own entity. `--json` carries the same data
    as `related`; `--format csv` keeps its previous columns (no `related`),
    and `tm aliquot list STOCK` is the tabular tube view.
    """
    ledger = resolve_ledger(ctx)
    try:
        record = ledger.stocks.show(ref)
        fmt = output_format(ctx, as_json)
        if fmt == "json":
            emit_read(record, fmt=fmt)
            return
        if fmt == "csv":
            emit_read(without_related(record), fmt=fmt)
            return
        emit_read(
            {
                key: value
                for key, value in record.items()
                if key not in {"aliquots", "related"}
            },
            fmt="table",
        )
        for line in related_lines(record.get("related")):
            typer.echo(line)
        typer.echo()
        Console().print(render_stock_aliquots(record.get("aliquots") or []))
    finally:
        ledger.close()


@stock_app.command("list")
def list_stocks_command(
    ctx: typer.Context,
    kind: str | None = typer.Argument(None, help="Only this stock kind."),
    available_only: bool = typer.Option(
        False,
        "--available-only",
        help="Only active stocks (at least one aliquot in stock).",
    ),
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
    """List stocks: every stock by default, active or not; --available-only
    keeps the active ones (at least one aliquot in stock). `--where` ANDs, and
    `--where-any` is one OR group ANDed with them.
    """
    ledger = resolve_ledger(ctx)
    try:
        base_allowed = (
            set(CORE_COLUMNS["stock"])
            | set(STOCK_VIEW_COLUMNS)
            | STOCK_LIST_COMPANION_COLUMNS
        )
        visible, customized = resolve_list_columns(
            ledger,
            object_type="stock",
            kind_name=kind,
            default=STOCK_LIST_COLUMNS,
            base_allowed=base_allowed,
            columns=columns,
            hide_columns=hide_columns,
        )
        sort_keys, numeric_columns = resolve_list_sort(
            ledger,
            object_type="stock",
            kind_name=kind,
            default=STOCK_LIST_COLUMNS,
            base_allowed=base_allowed,
            base_numeric=STOCK_LIST_NUMERIC_COLUMNS,
            sort=sort,
        )
        rows = ledger.stocks.ls(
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


@stock_app.command("edit")
@write_command
def edit_stock_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Stock id or alias."),
    set_values: list[str] = typer.Option(
        [], "--set", "-s", help="Field value as field=value; repeat for more fields."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed object as JSON."),
) -> None:
    """Update fields of an existing stock."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.stocks.edit(ref, values=set_values)
        emit_write(
            ledger,
            result,
            f"Edited stock {result['kind']} {result['id']}",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@stock_app.command("note")
@write_command
def note_stock_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Stock id or alias."),
    text: str | None = typer.Argument(None, help=TEXT_HELP),
    append: bool = typer.Option(False, "--append", help=APPEND_HELP),
    clear: bool = typer.Option(False, "--clear", help=CLEAR_HELP),
    as_json: bool = typer.Option(
        False, "--json", help="Print the changed object as JSON."
    ),
) -> None:
    """Edit one stock's notes in $VISUAL/$EDITOR, append to them, or clear them.

    `tm stock note REF [TEXT] [--append] [--clear]`: a bare REF opens the
    current note in the editor, `--append TEXT` appends TEXT, a bare
    `--append` opens an empty buffer and appends its result, and `--clear`
    sets the notes to NULL. TEXT is positional because this typer release
    cannot express an option with an optional value.
    """
    run_note_command(
        ctx,
        object_type="stock",
        ref=ref,
        text=text,
        append=append,
        clear=clear,
        as_json=as_json,
    )


def _echo_renumber_plan(result: dict[str, Any]) -> None:
    """Print the old → new mapping of a renumber run (stocks then aliquots)."""
    for rename in result["renames"]:
        typer.echo(f"stock   {rename['old']} -> {rename['new']}")
        for aliquot in rename["aliquots"]:
            typer.echo(f"aliquot {aliquot['old']} -> {aliquot['new']}")


@stock_app.command("renumber")
@write_command
def renumber_stocks_command(
    ctx: typer.Context,
    ref: list[str] = typer.Argument(
        None, help="One or more stock ids or aliases (required without --map)."
    ),
    new_id: str | None = typer.Option(
        None,
        "--id",
        help="New stock id for the single REF; must match the stock id strategy.",
    ),
    auto: bool = typer.Option(
        False,
        "--auto",
        help="Generate the new id(s) from the ledger's stock id strategy.",
    ),
    map_path: Path | None = typer.Option(
        None,
        "--map",
        help=(
            "Batch mapping file, one rename per line: OLD<TAB>NEW or OLD,NEW "
            "(OLD alone with --auto); # comments and blank lines are ignored."
        ),
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Print the old -> new mapping as JSON."
    ),
) -> None:
    """Renumber stocks to strategy-shaped ids, keeping the old ids as aliases."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.stocks.renumber(
            list(ref or []), new_id=new_id, auto=auto, map_path=map_path
        )
        session = ledger.last_write
        if json_output(ctx, as_json):
            emit_write(ledger, result, "", as_json=True)
        elif session is not None and session.dry_run:
            _echo_renumber_plan(result)
            echo_dry_run_sql(ledger, session.sql)
        else:
            _echo_renumber_plan(result)
            typer.echo(
                f"Renumbered {len(result['renames'])} stock(s) in one commit"
            )
    finally:
        ledger.close()


@stock_app.command("purge")
@write_command
def purge_stock_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Stock id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print the purged object as JSON."),
) -> None:
    """Hard-delete a stock and its own aliquots (explicit; no other reference may remain)."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.stocks.purge(ref)
        emit_write(
            ledger,
            result,
            f"Purged stock {result['id']} ({result['aliquots']} aliquot(s), "
            f"{result['events']} event(s) removed)",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()
