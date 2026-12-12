"""``tm aliquot`` commands (spec §6)."""

from __future__ import annotations

import json
import sys
from typing import Any

import typer

from tetramark.cli.form_commands import run_add_form_command
from tetramark.cli.messages import aliquots_add_message
from tetramark.cli.objects_common import emit_write
from tetramark.cli.options import (
    GlobalOptions,
    group,
    json_output,
    resolve_ledger,
    target_branch,
    write_command,
)
from tetramark.cli.output import (
    emit_read,
    output_format,
    resolve_columns,
    resolve_sort_keys,
    short_uuid_columns_for,
    short_uuid_ids,
    sort_rows,
)
from tetramark.cli.related import related_lines, without_related
from tetramark.core import objects
from tetramark.core.ledger import open as open_ledger
from tetramark.core.objects import plain_decimal
from tetramark.core.writelock import WriteLock
from tetramark.errors import EXIT_ERROR, LedgerError, UsageError
from tetramark.ops.history import event_line

aliquot_app = group(
    "Aliquots: the physical tubes that occupy box slots.\n\n"
    "Change placement with move, quantity with use, and status with status."
)

#: Record fields the human table does not print as key/value rows: ``path``
#: gets its own line, ``related`` its ``*`` lines, ``events`` its own section
#: and ``object`` (always ``aliquot``) is noise for a human.  JSON keeps them
#: all, exactly as the core returns them.
_TEXT_ONLY_KV_KEYS: tuple[str, ...] = ("path", "related", "events", "object")

#: Record fields holding a uuid id, shortened in the human table only (the way
#: ``tm stock list`` shortens ids); JSON and CSV keep the full ids.
_TEXT_UUID_KEYS: tuple[str, ...] = ("stock_id", "entity_id", "box_id")

#: The narrow columns ``tm aliquot list`` prints in table and CSV form; JSON
#: keeps the full :func:`~tetramark.core.objects.show_aliquot` record.  The
#: aliquot id is only shortened when the id strategy makes it a uuid (the
#: default datecode ids pass through unchanged).
#:
#: ``stock_notes`` is the owning **stock's** note: an aliquot has no note of
#: its own worth reading (it borrows the stock's), so every row repeats it.
#: The human table shows it as ``*notes`` (no space, so the column keeps its
#: width); the CSV and JSON keep the plain field name.
ALIQUOT_LIST_COLUMNS: tuple[str, ...] = (
    "id",
    "stock_kind",
    "status",
    "quantity",
    "unit",
    "label",
    "path",
    "stock_notes",
)

#: Every column ``--columns``/``--hide-columns`` accepts on ``tm aliquot list``:
#: the real record fields only.  The table header ``*notes`` is a display name,
#: not a column, so asking for it is an unknown-column error.
ALIQUOT_LIST_ALLOWED_COLUMNS: frozenset[str] = frozenset(
    {
        "id",
        "stock_id",
        "seq",
        "status",
        "quantity",
        "unit",
        "label",
        "stock_notes",
        "created_at",
        "aliases",
        "stock_kind",
        "entity_id",
        "box_id",
        "slot",
        "path",
        "in_stock",
        "object",
    }
)

#: Columns of ``tm aliquot list`` whose values sort numerically.
ALIQUOT_LIST_NUMERIC_COLUMNS: frozenset[str] = frozenset({"seq", "quantity"})

#: The human table headers that differ from the record's field name.  A ``*``
#: marks a value that does not come from the object's own properties (the
#: same convention the ``* entity`` related lines use).
ALIQUOT_LIST_HEADERS: dict[str, str] = {"stock_notes": "*notes"}

#: The key/value label the human ``tm aliquot show`` table prints for the
#: stock's note: ``* notes`` (with a space) marks it as the stock's value.
_SHOW_NOTES_LABEL = "* notes"


def _text_record(record: dict[str, Any]) -> dict[str, Any]:
    """One aliquot record as the entity/stock show key/value table renders it.

    The fields keep the record's own order; uuid ids become their shortest
    unique prefixes.  ``path`` is dropped here because it prints on its own
    line after the table, ``related`` because it prints as the ``*`` lines
    between them, ``events`` because it prints as its own section below them,
    and ``object`` is dropped as human noise.

    The stock's note is labelled ``* notes`` rather than ``stock_notes``: the
    ``*`` marks a value that is not the tube's own property, the way the
    ``* entity`` related line does.
    """
    rows = {
        (_SHOW_NOTES_LABEL if key == "stock_notes" else key): value
        for key, value in record.items()
        if key not in _TEXT_ONLY_KV_KEYS
    }
    shortened = short_uuid_ids([rows.get(key) for key in _TEXT_UUID_KEYS])
    for key, value in zip(_TEXT_UUID_KEYS, shortened, strict=True):
        if key in rows:
            rows[key] = value
    return rows


def _csv_record(record: dict[str, Any]) -> dict[str, Any]:
    """The record as the flat CSV row prints it: the tube's own fields only.

    The events are a list of rows, not a cell, so the flat record leaves them
    out; ``tm history ALQ --format csv`` prints them, one row per event.  The
    ``related`` object is dropped too (:func:`~tetramark.cli.related.without_related`),
    so the CSV keeps exactly the columns it had before the relation lines.
    """
    flat = without_related(record)
    return {key: value for key, value in flat.items() if key != "events"}


def _echo_events(events: list[dict[str, Any]]) -> None:
    """The tube's event trail: a count and one line per event, oldest first.

    The lines are the history renderer's own event lines, so the same event
    reads the same here and in ``tm history``.
    """
    typer.echo(f"events  {len(events)}")
    for event in events:
        typer.echo(f"  {event_line(event)}")


def _inherited_line(text_record: dict[str, Any]) -> str:
    """The line that names where the tube's note comes from.

    An aliquot has no note of its own worth reading: it borrows the owning
    stock's.  The ``* notes`` row of the key/value table carries that value,
    and this line says which stock it belongs to -- the same ``*`` convention
    the related lines use for a value that is not the object's own property.

    ``text_record`` is the already-shortened :func:`_text_record` output, so
    the id is exactly the ``stock_id`` the table prints (a uuid id as the same
    unique short prefix, never a second, independently shortened one).

    It prints after the related ``*`` lines, so every ``*`` line of the show
    output sits together between the field block and the ``path:`` line.
    """
    return f"* inherited from stock {text_record.get('stock_id')}"


def _use_line(result: dict[str, Any]) -> str:
    """The human line of ``tm aliquot use`` (spec §6).

    The line names the amount used and ends with the message, e.g.
    ``Used all 200 ml from X (consumed): <msg>``.  A tube that is emptied
    says "all" (an explicit use of the whole remainder says the same), a
    partial use names what is left, and a tube without a quantity says
    "all of" because the amount is unknown.
    """
    aliquot_id = str(result.get("id"))
    status = str(result.get("status"))
    message = str(result.get("message") or "")
    used_amount = result.get("used_amount")
    used_unit = result.get("used_unit")
    if used_amount is None:
        return f"Used all of {aliquot_id} ({status}): {message}"
    amount_text = f"{used_amount} {used_unit}".strip()
    left = result.get("quantity")
    if left is None or plain_decimal(left) == "0":
        return f"Used all {amount_text} from {aliquot_id} ({status}): {message}"
    left_text = f"{plain_decimal(left)} {used_unit}".strip()
    return (
        f"Used {amount_text} from {aliquot_id} ({status}, {left_text} left): "
        f"{message}"
    )


def run_add_aliquots(
    ctx: typer.Context,
    stock: str,
    *,
    count: int | None,
    box: str | None,
    slots: list[str],
    quantity: str | None,
    unit: str | None,
    status: str | None,
    ids: list[str] | None = None,
    as_json: bool,
) -> None:
    """The one write behind ``tm aliquot add`` and ``tm stock aliquot``.

    Both commands are CLI sugar over ``ledger.aliquots.add``; sharing this body
    is what keeps their human line, JSON, Dolt commit and exit codes identical.
    The caller holds the ledger's write lock through ``@write_command``.
    """
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.aliquots.add(
            stock,
            count=count,
            box=box,
            slots=slots,
            quantity=quantity,
            unit=unit,
            status=status,
            ids=ids or None,
        )
        emit_write(
            ledger,
            result,
            aliquots_add_message(result),
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@aliquot_app.command("add")
@write_command
def add_aliquots_command(
    ctx: typer.Context,
    stock: str = typer.Argument(..., help="Stock id or alias."),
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
    quantity: str | None = typer.Option(
        None, "--quantity", "-q", help="Quantity for each new aliquot."
    ),
    unit: str | None = typer.Option(None, "--unit", "-u", help="Unit of --quantity."),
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
    """Add aliquots to an existing stock."""
    run_add_aliquots(
        ctx,
        stock,
        count=count,
        box=box,
        slots=slot,
        quantity=quantity,
        unit=unit,
        status=status,
        ids=explicit_ids,
        as_json=as_json,
    )


@aliquot_app.command("add-form")
def add_aliquots_form_command(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Print the created objects as JSON."),
) -> None:
    """Interactively add aliquots to a stock (for people; agents use 'add')."""
    run_add_form_command(ctx, "aliquot", as_json=as_json)


@aliquot_app.command("show")
def show_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(
        ..., help="Aliquot id (<stock>.<seq>, never shortened) or one of its aliases."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
) -> None:
    """Show one tube: its status, quantity, stock, box path and events.

    The record covers the aliquot row, its sorted aliases, the owning stock's
    kind, entity and note, the box/slot, the path read from the box nesting
    and the tube's own events, oldest first.  The table prints the fields, then
    the `*` lines -- the `* entity` line of the owning stock's entity (its JSON
    `related` object) and the `* inherited from stock <id>` line that names the
    stock the `* notes` row belongs to -- then the path and one line per
    event; `--json` prints the whole record, events and `related` included, and
    `--format csv` the flat record without the events (they are rows, not a
    cell: `tm history ALQ --format csv` prints them) and without `related`.
    The stock kind's own fields are in `tm stock show`, and the Dolt commits
    are in `tm history`.  The rich per-stock listing is `tm aliquot list
    STOCK`.
    """
    ledger = resolve_ledger(ctx)
    try:
        record = ledger.aliquots.show(ref)
        fmt = output_format(ctx, as_json)
        if fmt == "json":
            emit_read(record, fmt=fmt)
            return
        if fmt == "csv":
            emit_read(_csv_record(record), fmt=fmt)
            return
        text_record = _text_record(record)
        emit_read(text_record, fmt="table")
        for line in related_lines(record.get("related")):
            typer.echo(line)
        typer.echo(_inherited_line(text_record))
        if record.get("path"):
            typer.echo(f"path: {record['path']}")
        _echo_events(list(record.get("events") or []))
    finally:
        ledger.close()


@aliquot_app.command("list")
def list_aliquots_command(
    ctx: typer.Context,
    stock: str | None = typer.Argument(
        None, help="Only the tubes of this stock (id or alias)."
    ),
    kind: str | None = typer.Option(
        None, "--kind", "-k", help="Only tubes of this stock kind."
    ),
    box: str | None = typer.Option(
        None,
        "--box",
        "-b",
        help="Only tubes in this box (name/id/alias) or any box nested inside it.",
    ),
    status: list[str] = typer.Option(
        [],
        "--status",
        help=(
            "Only these statuses (repeatable; ANDs with --available-only and "
            "--not-in-stock)."
        ),
    ),
    available_only: bool = typer.Option(
        False,
        "--available-only",
        help="Only the tubes that are in stock.",
    ),
    not_in_stock: bool = typer.Option(
        False,
        "--not-in-stock",
        help="Only the tubes that are not in stock (missing/consumed/thawed audit).",
    ),
    where: list[str] = typer.Option(
        [],
        "--where",
        "-w",
        help="Filter FIELD<op>VALUE with = ~ != !~ < <= > >=; repeat to AND; "
        "FIELD= matches empty. Filter status with --status.",
    ),
    where_any: list[str] = typer.Option(
        [],
        "--where-any",
        help="One OR group: a tube must match one of these filters, ANDed "
        "with every --where. Same syntax and operators as --where; a field "
        "may repeat here, e.g. 'label~^cl' or 'label~^ctl'. Filter status "
        "with --status.",
    ),
    columns: list[str] = typer.Option(
        [],
        "--columns",
        help="Add columns to the default set: a record field such as "
        "`stock_id`, `aliases` or `in_stock`; repeatable and comma-separated.",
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
    """List tubes: every status by default.

    Add `--available-only` for the tubes that are in stock, or
    `--not-in-stock` for the tubes that left stock; the two cannot be
    combined.  `--status` narrows the same listing and intersects with either
    scope.  `--where` accepts every shared operator (`=`, `~`, `!=`, `!~`, `<`,
    `<=`, `>`, `>=`) and `--where-any` is one OR group ANDed with them.
    Ordered comparisons are typed: `seq` numeric, `quantity` decimal,
    `created_at` ISO date/datetime, other columns in collation order; `=` and
    `!=` compare the raw text.  `stock_notes` filters on the owning stock's
    note (the tube borrows it).  The table prints id, stock kind, status,
    quantity, unit, label, path and the stock's note as `*notes`; `--json`
    prints the same record `tm aliquot show` prints, without the events: a
    list never reads a tube's event trail.  `--columns` and `--hide-columns`
    adjust the printed columns; `--sort` orders the rows by any record column;
    both take the record's own field names (`stock_notes`, not the table header
    `*notes`).
    """
    ledger = resolve_ledger(ctx)
    try:
        visible, customized = resolve_columns(
            ALIQUOT_LIST_COLUMNS,
            columns=columns,
            hide_columns=hide_columns,
            allowed=ALIQUOT_LIST_ALLOWED_COLUMNS,
        )
        sort_keys = resolve_sort_keys(sort, allowed=ALIQUOT_LIST_ALLOWED_COLUMNS)
        rows = ledger.aliquots.ls(
            stock,
            kind=kind,
            box=box,
            status=status,
            in_stock=False if not_in_stock else None,
            available_only=available_only,
            where=where,
            where_any=where_any,
        )
        if sort_keys:
            rows = sort_rows(
                rows,
                sort_keys,
                numeric_columns=ALIQUOT_LIST_NUMERIC_COLUMNS,
            )
        emit_read(
            rows,
            fmt=output_format(ctx, as_json),
            columns=visible,
            short_uuid_columns=short_uuid_columns_for(visible),
            headers=ALIQUOT_LIST_HEADERS,
            project_json=customized,
        )
    finally:
        ledger.close()


@aliquot_app.command("edit")
@write_command
def edit_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Aliquot id or alias."),
    set_values: list[str] = typer.Option(
        [], "--set", "-s", help="Field value as field=value; repeat for more fields."
    ),
    message: str | None = typer.Option(
        None,
        "-m",
        "--message",
        help="Why the current value was corrected; trimmed and stored on the edit event.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed aliquot as JSON."),
) -> None:
    """Correct quantity, unit or created_at; other columns have their own commands.

    An edit corrects the stored value, not history: the create/use/move events
    keep what really happened, and a corrected quantity is the *remaining*
    amount.  ``quantity`` must be finite and greater than 0 (``tm aliquot use``
    records consumption), quantity and unit must end up both set or both empty,
    and ``created_at`` is an ISO datetime that cannot be cleared.  ``label``,
    ``status``, ``box_id``/``slot`` and the identity columns ``id``/``stock_id``/
    ``seq`` are refused with the command that owns them.  The tube's own
    ``notes`` column is gone (an aliquot borrows its stock's note: `tm aliquot
    show` and `tm aliquot list` print it as ``* notes``/``*notes``).  One edit
    is one Dolt commit and appends one ``edit`` event whose message is the
    field summary plus ``; reason: <MSG>`` when ``-m`` is given.
    """
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.aliquots.edit(ref, values=set_values, message=message)
        emit_write(
            ledger,
            result,
            f"Edited aliquot {result['id']}: {result['changes']}",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@aliquot_app.command("move")
@write_command
def move_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Aliquot id or alias."),
    box: str = typer.Option(..., "--box", "-b", help="Destination box name/id/alias."),
    slot: str | None = typer.Option(None, "--slot", "-s", help="Destination slot."),
    status: str | None = typer.Option(
        None,
        "--status",
        help=(
            "Status the tube takes when it was not in stock (default: the set's "
            "single in-stock status; required when it has several). When the "
            "tube is already in stock, --status must name another in-stock "
            "status and the normal transition rule applies."
        ),
    ),
    message: str = typer.Option(
        ...,
        "--message",
        "-m",
        help=(
            "Why the tube was moved (required; trimmed and stored on the "
            "move event)."
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed aliquot as JSON."),
) -> None:
    """Move an aliquot to another box/slot; -m/--message is required.

    Placing the tube puts it back in stock when it was not; -m/--message is
    trimmed, refused when empty, and recorded on the move event.
    """
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.aliquots.move(
            ref, box=box, slot=slot, status=status, message=message
        )
        location = box if slot is None else f"{box}:{slot}"
        line = f"Moved aliquot {result['id']} to {location}"
        if result.get("old_status") != result.get("status"):
            line += f" (status {result['old_status']} -> {result['status']})"
        emit_write(
            ledger,
            result,
            line,
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


def _preview_quantity(quantity: Any, unit: str | None) -> str:
    if quantity is None:
        return "unknown"
    return " ".join(part for part in (plain_decimal(quantity), unit) if part)


def _preview_place(box: str | None, slot: str | None) -> str:
    if box is None:
        return "unplaced"
    return f"{box}:{slot}" if slot is not None else box


def _preview_aliquot_use(plan: objects.AliquotUsePlan) -> None:
    operation = "Revert use of aliquot" if plan.is_revert else "Use aliquot"
    lines = [
        f"{operation} {plan.id}",
        f"Reason: {json.dumps(plan.message, ensure_ascii=False)}",
        f"Quantity: {_preview_quantity(plan.quantity_before, plan.unit_before)}"
        f" -> {_preview_quantity(plan.quantity_after, plan.unit_after)}",
    ]
    if plan.status_before != plan.status_after:
        lines.append(f"Status: {plan.status_before} -> {plan.status_after}")
    before_place = _preview_place(plan.box_name_before or plan.box_before, plan.slot_before)
    after_place = _preview_place(plan.box_name_after or plan.box_after, plan.slot_after)
    if before_place != after_place:
        lines.append(f"Placement: {before_place} -> {after_place}")
    if plan.target_event_id is not None:
        lines.append(f"Original use event {plan.target_event_id} at {plan.target_event_at}")
        if plan.target_event_message:
            original_reason = json.dumps(plan.target_event_message, ensure_ascii=False)
            lines.append(f"Original reason: {original_reason}")
    typer.echo("\n".join(lines), err=True)


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


@aliquot_app.command("use")
def use_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Aliquot id or alias."),
    amount: str | None = typer.Argument(
        None,
        help=(
            "Amount consumed (decimal); it comes with UNIT. Leave both out "
            "to use everything left."
        ),
    ),
    unit: str | None = typer.Argument(
        None, help="Unit of AMOUNT; it must match the aliquot's unit."
    ),
    message: str = typer.Option(
        ...,
        "--message",
        "-m",
        help="Reason for the use or reversal (required and stored on the event).",
    ),
    revert_last: bool = typer.Option(
        False, "--revert-last", help="Reverse the latest use. Leave out AMOUNT and UNIT."
    ),
    yes: bool = typer.Option(False, "--yes", help="Confirm without an interactive prompt."),
    as_json: bool = typer.Option(False, "--json", help="Print the changed aliquot as JSON."),
) -> None:
    """Use part or all of an aliquot, or reverse its latest use.

    AMOUNT and UNIT come together. Leaving both out uses everything left
    unless --revert-last is set. Review the preview and confirm the write,
    or pass --yes to confirm in a script. --dry-run requires no confirmation.
    """
    if revert_last and (amount is not None or unit is not None):
        raise UsageError("--revert-last cannot be combined with AMOUNT or UNIT")
    ledger = resolve_ledger(ctx)
    try:
        branch = target_branch(ledger)
        if not branch:
            raise LedgerError("Cannot determine the target branch for aliquot use")
        plan = objects.plan_aliquot_use(
            ledger, ref, amount, unit, message=message, revert_last=revert_last
        )
        needs_confirmation = not ledger.dry_run and not yes
        if needs_confirmation and not _stdin_is_tty():
            raise UsageError(
                "tm aliquot use requires confirmation; pass --yes in non-interactive mode"
            )
        _preview_aliquot_use(plan)
        if needs_confirmation:
            typer.echo("Confirm? [y/N] ", err=True, nl=False)
            if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
                typer.echo("Cancelled", err=True)
                raise typer.Exit(EXIT_ERROR)
        if ledger.dry_run:
            result = objects.apply_aliquot_use(ledger, plan)
        else:
            # Reload config and metadata after waiting for input, under the same
            # write lock that covers revalidation and the commit.
            options: GlobalOptions = ctx.obj
            lock = WriteLock(ledger.path, command="tm aliquot use")
            with lock, open_ledger(
                ledger.path, branch=options.branch, no_commit=ledger.no_commit
            ) as current:
                current._adopt_write_lock(lock)
                try:
                    if target_branch(current) != branch:
                        raise LedgerError(
                            "The target branch changed after preview; rerun the command"
                        )
                    result = objects.apply_aliquot_use(current, plan)
                finally:
                    current._release_adopted_write_lock()
        if revert_last:
            result_line = (
                f"Reverted use event {result['reverts_event_id']} for "
                f"{result['id']}: {result['message']}"
            )
        else:
            result_line = _use_line(result)
        emit_write(ledger, result, result_line, as_json=json_output(ctx, as_json))
    finally:
        ledger.close()


@aliquot_app.command("status")
@write_command
def status_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Aliquot id or alias."),
    status: str = typer.Argument(
        ..., help="New status (from the stock kind's status set)."
    ),
    message: str | None = typer.Option(
        None,
        "-m",
        "--message",
        help=(
            "Why the status changed; required with --force. Trimmed and "
            "stored in aliquot_event.message."
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Override a transition rule; requires -m/--message and records "
            "aliquot_event.forced = TRUE (tm check accepts the event)."
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed aliquot as JSON."),
) -> None:
    """Change an aliquot's status, following its stock kind's transition rules."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.aliquots.status(ref, status, message=message, force=force)
        message = (
            f"Status of {result['id']}: {result['old_status']} -> {result['status']}"
        )
        if result.get("forced"):
            message += " (forced)"
        emit_write(
            ledger,
            result,
            message,
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@aliquot_app.command("label")
@write_command
def label_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Aliquot id or alias."),
    label: str = typer.Argument(..., help="The label to write on the tube."),
    replace: bool = typer.Option(
        False,
        "--replace",
        help=(
            "Replace an existing label: the old label is kept as an alias of "
            "the aliquot and the new one is set."
        ),
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the changed aliquot as JSON."),
) -> None:
    """Set an aliquot's label; --replace moves an existing label to its aliases.

    A tube without a label gets LABEL.  A tube that already has a different
    label is refused unless --replace is given; then the old label becomes an
    alias (it keeps resolving the tube) and LABEL is set, in one commit.
    """
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.aliquots.label(ref, label, replace=replace)
        line = f"Labelled aliquot {result['id']} {result['label']!r}"
        if result.get("old_label"):
            line += f" (old label {result['old_label']!r} kept as an alias)"
        emit_write(
            ledger,
            result,
            line,
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()


@aliquot_app.command("purge")
@write_command
def purge_aliquot_command(
    ctx: typer.Context,
    ref: str = typer.Argument(..., help="Aliquot id or alias."),
    as_json: bool = typer.Option(False, "--json", help="Print the purged id as JSON."),
) -> None:
    """Hard-delete an aliquot, its events and its aliases (explicit; no soft status)."""
    ledger = resolve_ledger(ctx)
    try:
        result = ledger.aliquots.purge(ref)
        emit_write(
            ledger,
            result,
            f"Purged aliquot {result['id']} ({result['events']} event(s), "
            f"{result['aliases']} alias(es) removed)",
            as_json=json_output(ctx, as_json),
        )
    finally:
        ledger.close()
