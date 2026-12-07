"""``tm find``: resolve a handle to objects (spec §6).

Search precedence follows the zsqlab ``find_entity.sh`` reference:

1. an exact core id (entity, stock, aliquot or box);
2. an alias (per object type, so one alias text may hit several);
3. a name, core ``notes``, or a ``string``/``text`` field of a kind table,
   case-insensitively;
4. an ``aliquot_event.message`` (spec >= 7): the free-text note of a ``create``,
   ``move``, ``use``, ``status`` or ``edit`` event.  A matched event reports its
   aliquot, once however many of its events match, and ranks in the field tier.

Every hit carries the object type, kind, id, a human summary, its location
(``Freezer/Shelf/Box:A1`` for aliquots and everything above them) and the way
it matched.  The result list is ranked: exact id, exact alias, exact name, then
name prefix, alias prefix, name substring, alias substring, and field matches
last.  Ties are broken by object type and id so output is stable.

Without ``-E`` the search is deliberately literal: ``%`` and ``_`` are ordinary
characters (LOCATE, not LIKE), matching the reference script.  Whitespace in
the query is *not* split into tokens; the whole trimmed string is one handle.
A caller that needs token splitting (SnapGene file names) can call ``find``
once per token.

With ``-E`` (``regex=True``) the query is a SQL (ICU) regular expression and
the database matches it case-insensitively: the pattern is prefixed with
``(?i)``.  It is searched over the same places (ids, aliases, names, kind
``string``/``text`` fields).  A regex has no exact/prefix/substring sub-tiers,
so the scores collapse to one per tier: id > alias > name > field.  An invalid
pattern is a usage error; there is no literal fallback.

``--where`` and ``--where-any`` reuse the shared filter backend of
:mod:`tetramark.core.filters` (``field=value`` / ``field~pattern``, the same
operators).  A hit must satisfy every ``--where`` filter (AND) and at least one
``--where-any`` filter (the one OR group); only entity/stock/box kinds and
aliquots that have *every* ``--where`` field take part, and a kind or aliquot
drops the ``--where-any`` alternatives whose field it lacks.  With no query,
the filters alone list the matching objects (``match`` is ``"filter"``), sorted
by object type, kind and id.

The statements are built first and fetched by a single
:meth:`Driver.query_many`; only an invalid pattern (error-path probes) or an
``=`` filter on a ``ref`` field (the shared coercion may resolve the ref) can
cost extra queries.  :func:`search` is one pure pass and :func:`find` the thin
orchestration around it, so Tetramark-53r.1 can add a zero-hit rewrite fallback
without changing the search core.

``find.rewrites`` rules (``ledger.yaml``, see
:class:`tetramark.schema.model.FindConfig`) may rewrite a *literal* query --
never a ``-E`` pattern and never a ``--where``/``--where-any`` pattern.  By
default a query with zero hits is retried with every rule, in one batch, and
the first rule that produces hits is shown; ``--with-rewrite`` always runs
every rule next to the original query in the same batch and appends its hits
below the original ones
(ordered by rule, then tier; an object found both ways keeps its original
entry).  A rewrite hit's ``match`` is ``"<tier> via <rule>"`` and its JSON row
carries ``rewrite: {rule, query}``.  Single-object resolution
(:func:`resolve_any` and the show/history/lineage paths) never rewrites; their
not-found errors point at ``tm find`` instead.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from tetramark.core.events import require_spec7_event_columns
from tetramark.core.filters import (
    Filter,
    build_any_condition,
    build_conditions,
    check_fields,
    coerce_value,
    empty_condition,
    filter_fields,
    parse_filters,
    pattern_is_invalid,
    regex_usage_error,
    validate_patterns,
)
from tetramark.core.objects import (
    OBJECT_TYPES,
    _CORE_FILTERS,
    _aliquot_empty_condition,
    _aliquot_ordered_coerce,
    _box_paths,
    box_kind_columns,
    box_kind_from,
    status_is_in_stock,
)
from tetramark.errors import LedgerError, UsageError, try_find_hint
from tetramark.schema.ddl import CORE_COLUMNS, STOCK_VIEW_COLUMNS
from tetramark.schema.model import FieldType, Kind, Rewrite

if TYPE_CHECKING:  # pragma: no cover - import only for type checkers
    from tetramark.core.ledger import Ledger
    from tetramark.schema.model import EffectiveSchema

__all__ = [
    "FIND_BASE_COLUMNS",
    "OBJECT_ORDER",
    "RANKS",
    "REGEX_RANKS",
    "find",
    "find_allowed_columns",
    "resolve_any",
    "search",
]

#: Stable tie-break order for equal scores.
OBJECT_ORDER: dict[str, int] = {
    "entity": 0,
    "stock": 1,
    "aliquot": 2,
    "box": 3,
}

#: Match tiers.  Higher wins; the ``match`` label names the winning tier.
RANKS: dict[str, int] = {
    "id": 1000,
    "alias": 900,
    "name_exact": 800,
    "name_prefix": 700,
    "alias_prefix": 690,
    "name_contains": 600,
    "alias_contains": 590,
    "field_exact": 500,
    "field_contains": 400,
}

#: Regex match tiers: ``-E`` has no exact/prefix/substring sub-tiers, so the
#: scores collapse to one per tier (id > alias > name > field); ties are broken
#: by object type, kind and id exactly like the literal search.
REGEX_RANKS: dict[str, int] = {
    "id": RANKS["id"],
    "alias": RANKS["alias"],
    "name": RANKS["name_exact"],
    "field": RANKS["field_exact"],
}

#: The label and score of a hit selected by ``--where`` alone (no query).
FILTER_MATCH = "filter"
FILTER_SCORE = 0

#: Marker column of a regex scan: whether the *name* column matched (vs a
#: kind ``string``/``text`` field).
_NAME_MARKER = "__tm_name_match"

#: The ``where=`` argument of the Python API and the CLI option values.
Where = Iterable[str] | Mapping[str, Any] | None

#: Core aliquot columns available to ``--where`` / ``--where-any`` in ``tm find``.
#: Includes ``status`` because ``tm find`` has no dedicated ``--status`` option.
_FIND_ALIQUOT_FIELDS: frozenset[str] = _CORE_FILTERS["aliquot"] | {"status"}

#: Columns every result row already carries, so asking for only these costs no
#: extra SQL.  ``emit_read`` prints a base column even when it is not in the
#: visible set (the record always holds it); ``--columns`` only *adds* fields.
FIND_BASE_COLUMNS: frozenset[str] = frozenset(
    {
        "rank",
        "object",
        "kind",
        "id",
        "name",
        "summary",
        "location",
        "aliases",
        "match",
        "score",
        "rewrite",
        "event",
    }
)

#: Aliquot fields ``--columns`` can fetch on demand.  ``stock_notes`` and
#: ``status`` come from the shared filter set; the rest are view/join values
#: the plain hit does not carry (``in_stock`` is derived from ``status`` via
#: the ledger schema's status set).
_FIND_ALIQUOT_COLUMNS: frozenset[str] = _FIND_ALIQUOT_FIELDS | {
    "stock_kind",
    "entity_id",
    "path",
    "in_stock",
}


def find_allowed_columns(ledger: Ledger) -> set[str]:
    """Every column ``tm find --columns`` can show on this ledger.

    The default hit columns, the core columns of the three extensible objects,
    the generated stock-view columns, the aliquot fields and every field of
    every entity/stock/box kind.  Kind fields are ledger-specific, which is why
    the CLI validates a column name against the *opened* ledger.
    """
    allowed = set(FIND_BASE_COLUMNS)
    for object_type in ("entity", "stock", "box"):
        allowed |= set(CORE_COLUMNS[object_type])
        for kind in ledger.schema.kinds_for(object_type).values():
            allowed |= set(kind.fields)
    allowed |= set(STOCK_VIEW_COLUMNS)
    allowed |= set(_FIND_ALIQUOT_COLUMNS)
    return allowed


def _quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


# ---------------------------------------------------------------------------
# Lookups shared with history
# ---------------------------------------------------------------------------


def _core_row(ledger: Ledger, object_type: str, object_id: str) -> dict[str, Any] | None:
    rows = ledger.driver.query(
        f"SELECT * FROM {_quote(object_type)} WHERE {_quote('id')} = %s",
        (object_id,),
    )
    return dict(rows[0]) if rows else None


def _with_object_kind(
    ledger: Ledger, row: dict[str, Any], object_type: str
) -> dict[str, Any]:
    """Attach ``object`` (and the derived ``kind`` for aliquots) to a core row."""
    resolved = {**row, "object": object_type}
    if object_type == "aliquot":
        stocks = ledger.driver.query(
            "SELECT `kind` FROM `stock` WHERE `id` = %s",
            (row["stock_id"],),
        )
        if stocks:
            resolved["kind"] = stocks[0]["kind"]
    return resolved


def resolve_any(ledger: Ledger, ref: str) -> dict[str, Any]:
    """Resolve an id, a box name or an alias to one core row.

    The returned mapping is the core row plus an ``object`` key (and a
    ``kind`` key for aliquots, whose kind lives on their stock).  Ids win over
    box names, which win over aliases (the same order ``box show`` uses).  An
    alias shared by several object types is ambiguous and raises
    :class:`UsageError`.
    """
    text = str(ref).strip()
    if not text:
        raise UsageError("an object id or alias must not be empty")

    for object_type in OBJECT_TYPES:
        row = _core_row(ledger, object_type, text)
        if row is not None:
            return _with_object_kind(ledger, row, object_type)

    boxes = ledger.driver.query(
        f"SELECT * FROM {_quote('box')} WHERE {_quote('name')} = %s", (text,)
    )
    if boxes:
        return _with_object_kind(ledger, dict(boxes[0]), "box")

    aliases = ledger.driver.query(
        f"SELECT {_quote('object_type')}, {_quote('object_id')} "
        f"FROM {_quote('alias')} WHERE LOWER({_quote('alias')}) = LOWER(%s) "
        f"ORDER BY {_quote('object_type')}",
        (text,),
    )
    resolved: dict[tuple[str, str], dict[str, Any]] = {}
    for alias_row in aliases:
        object_type = str(alias_row["object_type"])
        object_id = str(alias_row["object_id"])
        row = _core_row(ledger, object_type, object_id)
        if row is not None:
            resolved[(object_type, object_id)] = _with_object_kind(
                ledger, row, object_type
            )
    if len(resolved) == 1:
        return next(iter(resolved.values()))
    if len(resolved) > 1:
        kinds = ", ".join(
            f"{row['object']} {row['id']}" for row in resolved.values()
        )
        raise UsageError(
            f"alias {text!r} is ambiguous: it names {kinds}; pass the object id"
        )
    raise LedgerError(
        f"unknown object {text!r} (no such id, box name or alias)"
        f"{try_find_hint(text)}"
    )


# ---------------------------------------------------------------------------
# Kind-table columns
# ---------------------------------------------------------------------------


def _view_columns(object_type: str, kind: Kind) -> list[str]:
    """Columns of ``v_<object>_<kind>`` (core columns then kind fields)."""
    core = list(CORE_COLUMNS[object_type])
    overridden = {name for name in kind.fields if name in core}
    columns = [name for name in core if name not in overridden]
    columns.extend(kind.fields)
    return columns


#: Core free-text columns present on ``entity``, ``stock`` and ``box`` views
#: that are not declared in ``kind.fields`` yet still hold user-authored text.
_CORE_TEXT_COLUMNS: frozenset[str] = frozenset({"notes"})


def _search_columns(kind: Kind, view_columns: list[str]) -> tuple[list[str], list[str]]:
    """The name columns and the other string/text columns of a kind view."""
    name_columns = ["name"] if "name" in view_columns else []
    text_columns = [
        name
        for name in view_columns
        if name not in name_columns
        and (
            (
                name in kind.fields
                and kind.fields[name].type in (FieldType.string, FieldType.text)
            )
            or (name not in kind.fields and name in _CORE_TEXT_COLUMNS)
        )
    ]
    return name_columns, text_columns


# ---------------------------------------------------------------------------
# The read batch
# ---------------------------------------------------------------------------


class _ReadBatch:
    """Statements of one find pass, run by a single ``driver.query_many``.

    Every lookup is appended here first, so the search never pays one dolt
    process per kind, per field or per hit.  Result-dependent lookups (an alias
    hit's kind/name, an aliquot's stock and status, a hit's name and location)
    are answered from the fixed enrichment maps in the same batch.
    """

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.positions: dict[str, int] = {}
        #: ``(object_type, kind, result index)`` per kind carrying the filters.
        self.filter_groups: list[tuple[str, str, int]] = []

    def add(self, key: str, sql: str, params: tuple[Any, ...] = ()) -> int:
        index = len(self.statements)
        self.positions[key] = index
        self.statements.append((sql, params))
        return index

    def add_enrichment(self) -> None:
        """The identity, alias and location maps every hit is built from."""
        self.add(
            "aliases",
            f"SELECT {_quote('object_type')}, {_quote('object_id')}, {_quote('alias')} "
            f"FROM {_quote('alias')} ORDER BY {_quote('object_type')}, {_quote('alias')}",
        )
        self.add(
            "locations",
            "SELECT l.`aliquot_id` AS `aliquot_id`, l.`stock_id` AS `stock_id`, "
            "s.`entity_id` AS `entity_id`, "
            "COALESCE(l.`location`, l.`box_path`) AS `location` "
            "FROM `v_aliquot_location` l JOIN `stock` s ON s.`id` = l.`stock_id`",
        )
        self.add("entities", "SELECT `id`, `name`, `kind` FROM `entity`")
        self.add("stocks", "SELECT `id`, `entity_id`, `kind` FROM `stock`")
        self.add("boxes", "SELECT `id`, `name`, `parent_box_id`, `kind` FROM `box`")
        self.add("aliquots", "SELECT `id`, `stock_id`, `status` FROM `aliquot`")


class _IdentityMaps:
    """Identity, alias and location maps built from one batch's result sets.

    Loading them inside the search batch is what lets an alias hit, an id hit
    or a filter-only hit be enriched without a follow-up query.
    """

    def __init__(
        self,
        fetched: list[list[dict[str, Any]]],
        positions: Mapping[str, int],
        *,
        schema: EffectiveSchema,
    ) -> None:
        entity_rows = fetched[positions["entities"]]
        self.entity_names = {
            str(row["id"]): row.get("name") for row in entity_rows
        }
        self.entity_kinds = {
            str(row["id"]): str(row["kind"]) for row in entity_rows
        }
        stock_rows = fetched[positions["stocks"]]
        self.stock_entities = {
            str(row["id"]): str(row["entity_id"]) for row in stock_rows
        }
        self.stock_kinds = {
            str(row["id"]): str(row["kind"]) for row in stock_rows
        }
        box_rows = fetched[positions["boxes"]]
        self.box_names = {str(row["id"]): row.get("name") for row in box_rows}
        self.box_kinds = {str(row["id"]): str(row["kind"]) for row in box_rows}
        aliquot_rows = fetched[positions["aliquots"]]
        self.aliquot_stocks = {
            str(row["id"]): str(row["stock_id"]) for row in aliquot_rows
        }
        self.aliquot_statuses = {
            str(row["id"]): row.get("status") for row in aliquot_rows
        }
        # Availability, derived from the rows above and the schema's status
        # sets -- never from a hard-coded status name and with no extra SQL.
        status_sets: dict[str, Any] = {}
        self.in_stock_aliquots: set[str] = set()
        for aliquot_id, status in self.aliquot_statuses.items():
            stock_kind = self.stock_kinds.get(
                self.aliquot_stocks.get(aliquot_id, ""), ""
            )
            if stock_kind not in status_sets:
                status_sets[stock_kind] = schema.status_set(stock_kind)
            status_set = status_sets[stock_kind]
            if (
                status_set is not None
                and status is not None
                and status_is_in_stock(status_set, str(status))
            ):
                self.in_stock_aliquots.add(aliquot_id)
        self.active_stocks = {
            stock_id
            for aliquot_id, stock_id in self.aliquot_stocks.items()
            if aliquot_id in self.in_stock_aliquots
        }
        self.active_entities = {
            entity_id
            for stock_id in self.active_stocks
            if (entity_id := self.stock_entities.get(stock_id)) is not None
        }
        self.aliases = _alias_map(fetched[positions["aliases"]])
        (
            self.entity_locations,
            self.stock_locations,
            self.aliquot_locations,
        ) = _locations(fetched[positions["locations"]])
        self.box_paths = _box_paths(box_rows)

    def identity(
        self, object_type: str, object_id: str
    ) -> tuple[str, str | None] | None:
        """``(kind, name)`` of one object, or ``None`` when it does not exist."""
        if object_type == "entity":
            if object_id not in self.entity_kinds:
                return None
            return self.entity_kinds[object_id], self.entity_names.get(object_id)
        if object_type == "stock":
            if object_id not in self.stock_kinds:
                return None
            return self.stock_kinds[object_id], None
        if object_type == "box":
            if object_id not in self.box_kinds:
                return None
            return self.box_kinds[object_id], self.box_names.get(object_id)
        if object_type == "aliquot":
            if object_id not in self.aliquot_stocks:
                return None
            return self.stock_kinds.get(self.aliquot_stocks[object_id], ""), None
        return None

    def is_available(self, object_type: str, object_id: str) -> bool:
        """Whether one object passes the ``--available-only`` predicate.

        A box is a container, never a consumable, so it always passes.  An
        aliquot passes when its status is in stock for its owning stock kind's
        status set; a stock passes when it holds at least one such aliquot, and
        an entity when one of its stocks does.
        """
        if object_type == "box":
            return True
        if object_type == "aliquot":
            return object_id in self.in_stock_aliquots
        if object_type == "stock":
            return object_id in self.active_stocks
        if object_type == "entity":
            return object_id in self.active_entities
        return False


def _add_search_statements(
    batch: _ReadBatch,
    ledger: Ledger,
    text: str,
    *,
    regex: bool,
    prefix: str = "",
) -> list[tuple[str, list[str], list[str], int]]:
    """Append the id, alias and kind-text statements of one search.

    ``prefix`` namespaces the batch keys so several search passes can share one
    ``query_many`` batch (``--with-rewrite`` runs the original query and every
    rewrite together).  Returns this pass's ``(object_type, name columns, text
    columns, result index)`` scans; :func:`_collect_hits` reads them back.
    """
    pattern = _regex_pattern(text) if regex else ""
    needle = text.lower()
    scans: list[tuple[str, list[str], list[str], int]] = []

    # 1. Exact core ids (aliquot ids live on the aliquot table; their kind
    #    comes from the stock, not from the aliquot row).
    for object_type in ("entity", "stock", "aliquot", "box"):
        if object_type == "aliquot":
            sql = (
                "SELECT a.`id` AS `id`, s.`kind` AS `kind` "
                "FROM `aliquot` a JOIN `stock` s ON s.`id` = a.`stock_id` "
            )
            condition = "a.`id` REGEXP %s" if regex else "a.`id` = %s"
        else:
            sql = f"SELECT `id`, `kind` FROM {_quote(object_type)} "
            condition = "`id` REGEXP %s" if regex else "`id` = %s"
        batch.add(
            f"{prefix}id:{object_type}",
            sql + "WHERE " + condition,
            (pattern if regex else text,),
        )

    # 2. Aliases: an exact alias is its own tier; with -E every alias match is
    #    the alias tier (there is no prefix/substring distinction).
    if regex:
        batch.add(
            f"{prefix}alias_hits",
            f"SELECT {_quote('object_type')}, {_quote('object_id')}, {_quote('alias')} "
            f"FROM {_quote('alias')} WHERE {_quote('alias')} REGEXP %s "
            f"ORDER BY {_quote('object_type')}",
            (pattern,),
        )
    else:
        batch.add(
            f"{prefix}alias_hits",
            f"SELECT {_quote('object_type')}, {_quote('object_id')}, {_quote('alias')} "
            f"FROM {_quote('alias')} WHERE LOCATE(LOWER(%s), LOWER({_quote('alias')})) > 0 "
            f"ORDER BY {_quote('object_type')}",
            (needle,),
        )

    # 3. Name and kind string/text fields, one view per kind.
    for object_type in ("entity", "stock", "box"):
        kinds = ledger.schema.kinds_for(object_type)
        for kind_name in sorted(kinds):
            kind = kinds[kind_name]
            view_columns = _view_columns(object_type, kind)
            name_columns, text_columns = _search_columns(kind, view_columns)
            if not name_columns and not text_columns:
                continue
            search_columns = [*name_columns, *text_columns]
            select_columns = list(dict.fromkeys(["id", "kind", *search_columns]))
            # Spec 5 dropped the per-kind box views; search the core `box` row
            # joined with its `box_<kind>` row instead (same columns).
            if object_type == "box":
                column_sql = box_kind_columns(kind)
                expressions = {
                    column: column_sql[column] for column in select_columns
                }
                from_sql = box_kind_from(kind_name)
            else:
                expressions = {
                    column: _quote(column) for column in select_columns
                }
                from_sql = _quote(f"v_{object_type}_{kind_name}")

            select_items = [
                f"{expressions[column]} AS {_quote(column)}"
                for column in select_columns
            ]
            clauses: list[str] = []
            params: list[Any] = []
            if regex:
                if name_columns:
                    # Tell the match tier apart without a second scan: a name
                    # match outranks a field match, like the literal tiers.
                    select_items.append(
                        f"({expressions[name_columns[0]]} REGEXP %s) "
                        f"AS {_quote(_NAME_MARKER)}"
                    )
                    params.append(pattern)
                clauses = [
                    f"{expressions[column]} REGEXP %s" for column in search_columns
                ]
                params.extend([pattern] * len(search_columns))
            else:
                for column in search_columns:
                    clauses.append(
                        "LOCATE(LOWER(%s), LOWER(COALESCE("
                        f"{expressions[column]}, ''))) > 0"
                    )
                    params.append(needle)
            sql = (
                "SELECT "
                + ", ".join(select_items)
                + f" FROM {from_sql} WHERE "
                + " OR ".join(clauses)
            )
            index = batch.add(
                f"{prefix}scan:{object_type}:{kind_name}", sql, tuple(params)
            )
            scans.append((object_type, name_columns, text_columns, index))

    # 4. Aliquot event messages (spec >= 7).
    if regex:
        msg_sql = (
            f"SELECT a.{_quote('id')} AS {_quote('id')}, "
            f"s.{_quote('kind')} AS {_quote('kind')}, "
            f"e.{_quote('message')} AS {_quote('event')} "
            f"FROM {_quote('aliquot_event')} e "
            f"JOIN {_quote('aliquot')} a ON a.{_quote('id')} = e.{_quote('aliquot_id')} "
            f"JOIN {_quote('stock')} s ON s.{_quote('id')} = a.{_quote('stock_id')} "
            f"WHERE e.{_quote('message')} REGEXP %s "
            f"ORDER BY e.{_quote('id')}"
        )
        msg_params: tuple[Any, ...] = (pattern,)
    else:
        msg_sql = (
            f"SELECT a.{_quote('id')} AS {_quote('id')}, "
            f"s.{_quote('kind')} AS {_quote('kind')}, "
            f"e.{_quote('message')} AS {_quote('event')} "
            f"FROM {_quote('aliquot_event')} e "
            f"JOIN {_quote('aliquot')} a ON a.{_quote('id')} = e.{_quote('aliquot_id')} "
            f"JOIN {_quote('stock')} s ON s.{_quote('id')} = a.{_quote('stock_id')} "
            f"WHERE e.{_quote('message')} IS NOT NULL "
            f"AND LOCATE(LOWER(%s), LOWER(e.{_quote('message')})) > 0 "
            f"ORDER BY e.{_quote('id')}"
        )
        msg_params = (needle,)
    msg_index = batch.add(f"{prefix}scan:aliquot_event", msg_sql, msg_params)
    scans.append(("aliquot", [], ["event"], msg_index))
    return scans


def _add_filter_statements(
    batch: _ReadBatch,
    ledger: Ledger,
    filters: tuple[Filter, ...],
    where_any: tuple[Filter, ...] = (),
) -> None:
    """Append one id query per kind (and aliquot) that can express the filters.

    A kind or aliquot that lacks any ``--where`` field contributes nothing (a
    listing must never ignore a filter for a type that cannot express it), and
    so does a kind or aliquot that was given ``--where-any`` but declares none
    of its alternatives.  The surviving ``--where-any`` alternatives become one
    OR condition appended to the AND conditions.
    """
    if not filters and not where_any:
        return
    fields = filter_fields(filters)
    for object_type in ("entity", "stock", "box"):
        kinds = ledger.schema.kinds_for(object_type)
        for kind_name in sorted(kinds):
            kind = kinds[kind_name]
            columns = set(_CORE_FILTERS[object_type]) | set(kind.fields)
            if not fields.issubset(columns):
                continue
            # Spec 5 dropped the per-kind box views; filter the same row shape
            # by joining the core `box` row with its `box_<kind>` row.
            column_sql = (
                box_kind_columns(kind) if object_type == "box" else None
            )
            expressions = column_sql or {
                column: _quote(column) for column in columns
            }
            conditions, params = build_conditions(
                filters,
                expressions=expressions,
                coerce=lambda field, raw: coerce_value(
                    kind, field, raw, ledger=ledger, session=ledger.driver
                ),
                empty=lambda field, expression: empty_condition(
                    kind, field, expression
                ),
                kind=kind,
                option="--where",
            )
            any_condition, any_params = build_any_condition(
                where_any,
                expressions=expressions,
                coerce=lambda field, raw: coerce_value(
                    kind, field, raw, ledger=ledger, session=ledger.driver
                ),
                empty=lambda field, expression: empty_condition(
                    kind, field, expression
                ),
                kind=kind,
                option="--where-any",
            )
            # An OR group with no surviving alternative is false for this kind.
            if any_condition is None:
                if where_any:
                    continue
            else:
                conditions.append(any_condition)
                params.extend(any_params)
            from_sql = (
                box_kind_from(kind_name)
                if object_type == "box"
                else _quote(f"v_{object_type}_{kind_name}")
            )
            sql = f"SELECT {expressions['id']} AS {_quote('id')} FROM {from_sql}"
            if conditions:
                sql += " WHERE " + " AND ".join(conditions)
            index = batch.add(
                f"where:{object_type}:{kind_name}", sql, tuple(params)
            )
            batch.filter_groups.append((object_type, kind_name, index))

    if fields.issubset(_FIND_ALIQUOT_FIELDS):
        expressions = {
            field: f"a.{_quote(field)}"
            for field in _FIND_ALIQUOT_FIELDS
            if field != "stock_notes"
        }
        expressions["stock_notes"] = f"s.{_quote('notes')}"
        conditions, params = build_conditions(
            filters,
            expressions=expressions,
            coerce=None,
            empty=_aliquot_empty_condition,
            kind=None,
            option="--where",
            ordered_coerce=_aliquot_ordered_coerce(option="--where"),
        )
        any_condition, any_params = build_any_condition(
            where_any,
            expressions=expressions,
            coerce=None,
            empty=_aliquot_empty_condition,
            kind=None,
            option="--where-any",
            ordered_coerce=_aliquot_ordered_coerce(option="--where-any"),
        )
        if any_condition is not None or not where_any:
            if any_condition is not None:
                conditions.append(any_condition)
                params.extend(any_params)
            sql = (
                f"SELECT a.{_quote('id')} AS {_quote('id')}, "
                f"s.{_quote('kind')} AS {_quote('kind')} "
                f"FROM {_quote('aliquot')} a "
                f"JOIN {_quote('stock')} s ON s.{_quote('id')} = a.{_quote('stock_id')}"
            )
            if conditions:
                sql += " WHERE " + " AND ".join(conditions)
            index = batch.add("where:aliquot", sql, tuple(params))
            batch.filter_groups.append(("aliquot", "", index))


def _fetch(
    ledger: Ledger,
    batch: _ReadBatch,
    *,
    regex_query: str | None = None,
    filters: tuple[Filter, ...] = (),
    where_any: tuple[Filter, ...] = (),
) -> list[list[dict[str, Any]]]:
    """Run the batch, turning a refused pattern into a usage error.

    The database compiles patterns, so an invalid one is only known when the
    batch runs.  The error path may cost probe queries: it identifies the
    query's pattern first (``-E``), then the offending ``--where`` filter and
    then the offending ``--where-any`` one.
    """
    try:
        return ledger.driver.query_many(batch.statements)
    except LedgerError as error:
        if regex_query is not None and pattern_is_invalid(
            ledger.driver, _regex_pattern(regex_query)
        ):
            raise UsageError(_invalid_regex_message(regex_query)) from error
        usage = regex_usage_error(
            ledger.driver,
            filters,
            error,
            any_filters=where_any,
            option="--where",
        )
        if usage is None:
            raise
        raise usage from error


# ---------------------------------------------------------------------------
# Find
# ---------------------------------------------------------------------------


def search(
    ledger: Ledger,
    query: str,
    *,
    regex: bool = False,
    where: Where = (),
    where_any: Where = (),
    filters: tuple[Filter, ...] | None = None,
    any_filters: tuple[Filter, ...] | None = None,
    available_only: bool = False,
) -> list[dict[str, Any]]:
    """One search pass over one ledger (the pure core of :func:`find`).

    The hits are sorted but carry no ``rank`` (the orchestration numbers them).
    Exactly one search batch is built and fetched, though a ``=`` filter on a
    ``ref`` field may still resolve its ref through the shared coercion.  A
    zero-hit result is honest: no rewrite fallback lives here.  Tetramark-53r.1
    adds that in :func:`find`, which searches rewritten queries too and merges
    the hits; this function never ranks them.

    ``where`` is the AND filter syntax and ``where_any`` the one OR group;
    ``filters`` / ``any_filters`` are their already-parsed forms, which
    :func:`find` passes so each group is parsed once (the two are alternatives
    -- the parsed form wins when both are given).

    The pass always scans ``aliquot_event.message``, so a ledger still on the
    spec-6 event table (``note``/``purpose``) is refused up front by
    :func:`tetramark.core.events.require_spec7_event_columns` with the migration
    hint instead of a raw database error about the missing column.

    ``available_only`` keeps only in-stock aliquots, the stocks that hold one
    and the entities that own such a stock; boxes always stay (spec 7zn.1).
    """
    require_spec7_event_columns(ledger)
    parsed = (
        parse_filters(where, option="--where") if filters is None else filters
    )
    parsed_any = (
        parse_filters(where_any, option="--where-any", allow_repeats=True)
        if any_filters is None
        else any_filters
    )
    _check_where_fields(ledger, parsed, option="--where")
    _check_where_fields(ledger, parsed_any, option="--where-any")
    text = str(query).strip()
    if not text:
        raise UsageError("the search query must not be empty")
    return _search_pass(
        ledger,
        text,
        regex=regex,
        filters=parsed,
        any_filters=parsed_any,
        available_only=available_only,
    )


def find(
    ledger: Ledger,
    query: str | None = None,
    *,
    regex: bool = False,
    where: Where = (),
    where_any: Where = (),
    with_rewrite: bool = False,
    available_only: bool = False,
    extra_columns: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Search one ledger by id, alias, name, kind text and/or filters.

    ``query`` is literal unless ``regex`` is true, in which case it is a
    database (ICU) regular expression matched case-insensitively.  ``where``
    and ``where_any`` take the same ``field=value`` / ``field~pattern`` filters
    as the entity/stock/box/aliquot listings and apply to every hit: a hit must
    satisfy every ``where`` filter AND at least one ``where_any`` filter.  Only
    entity/stock/box kinds and aliquots that declare all ``where`` fields (and
    at least one ``where_any`` alternative) participate.  With filters and no
    query, every matching object is listed with ``match == "filter"``, sorted by
    object type, kind and id.  Passing neither a query nor a filter is a usage
    error.

    ``find.rewrites`` rules (``ledger.yaml``) rewrite a literal query only.
    By default they are a fallback for a query with zero hits: every rule is
    tried and the first one that produces hits is shown.  With ``with_rewrite``
    every rule runs next to the original query; original hits come first, then
    each rule's hits in rule order.  Rewrite hits carry
    ``match == "<tier> via <rule>"`` and ``rewrite == {"rule": ..., "query":
    ...}``; an object found both ways keeps its original entry.  A ``-E``
    pattern, a ``--where`` pattern and a ``--where-any`` pattern are never
    rewritten, and both filter groups narrow rewrite hits exactly like original
    ones.

    ``available_only`` narrows every pass (the original query, the zero-hit
    rewrite fallback, ``with_rewrite`` and the filter-only listing): an aliquot
    stays only when its status is in stock for its owning stock kind's status
    set, a stock only when it holds at least one such aliquot, and an entity
    only when one of its stocks does.  Boxes are containers, not consumables,
    and always stay.  The predicate is derived from the rows the search batch
    already fetches, so it costs no extra query.

    ``extra_columns`` names fields the caller wants on the hits beyond the
    built-in ones.  Nothing outside :data:`FIND_BASE_COLUMNS` is read unless it
    is asked for here; when at least one such field is requested and there are
    hits, one additional batched read fetches them (the kind views, the box
    kinds and the aliquot join).  A field a hit's type or kind does not have is
    simply absent from that row.
    """
    results = _find_rows(
        ledger,
        query,
        regex=regex,
        where=where,
        where_any=where_any,
        with_rewrite=with_rewrite,
        available_only=available_only,
    )
    return _with_extra_columns(ledger, results, extra_columns)


def _find_rows(
    ledger: Ledger,
    query: str | None = None,
    *,
    regex: bool = False,
    where: Where = (),
    where_any: Where = (),
    with_rewrite: bool = False,
    available_only: bool = False,
) -> list[dict[str, Any]]:
    """The ranked hits of :func:`find`, before ``extra_columns`` enrichment."""
    filters = parse_filters(where, option="--where")
    any_filters = parse_filters(
        where_any, option="--where-any", allow_repeats=True
    )
    _check_where_fields(ledger, filters, option="--where")
    _check_where_fields(ledger, any_filters, option="--where-any")
    text = "" if query is None else str(query).strip()
    if not text:
        if not filters and not any_filters:
            raise UsageError(
                "the search query must not be empty; pass a QUERY or at least "
                "one --where or --where-any filter"
            )
        return _rank(
            _filter_pass(
                ledger, filters, any_filters, available_only=available_only
            )
        )

    rewrites = [] if regex else ledger.config.find.rewrites_for(text)
    if not rewrites:
        return _rank(
            search(
                ledger,
                text,
                regex=regex,
                filters=filters,
                any_filters=any_filters,
                available_only=available_only,
            )
        )
    if with_rewrite:
        # The original query and every rewrite in one batch.  Original hits
        # first, then each rule's tier-sorted hits in rule order; a duplicate
        # object keeps the entry it already has.  This path builds its batch
        # directly, so the spec guard of :func:`search` must run here too (the
        # batch always scans ``aliquot_event.message``).
        require_spec7_event_columns(ledger)
        groups = _search_many(
            ledger,
            [text, *(rewrite.query for rewrite in rewrites)],
            regex=False,
            filters=filters,
            any_filters=any_filters,
            available_only=available_only,
        )
        return _merge_rewrites(groups[0], rewrites, groups[1:])

    results = search(
        ledger,
        text,
        regex=regex,
        filters=filters,
        any_filters=any_filters,
        available_only=available_only,
    )
    if results:
        return _rank(results)
    # Zero hits: try every rule in one batch and show the first rule whose
    # rewrite produces hits.  Each rule is matched against the *original*
    # query only, so rules never chain.
    groups = _search_many(
        ledger,
        [rewrite.query for rewrite in rewrites],
        regex=False,
        filters=filters,
        any_filters=any_filters,
        available_only=available_only,
    )
    for rewrite, hits in zip(rewrites, groups):
        if hits:
            return _rank(_annotate_rewrite(hits, rewrite))
    return []


def _with_extra_columns(
    ledger: Ledger,
    results: list[dict[str, Any]],
    extra_columns: Sequence[str],
) -> list[dict[str, Any]]:
    """Fetch and merge the requested non-base fields into ``results``.

    Zero extra SQL unless at least one requested column is outside
    :data:`FIND_BASE_COLUMNS` and there is at least one hit.  The fetch is one
    ``query_many`` batch: one ``SELECT * FROM v_<object>_<kind>`` per kind that
    appears in the hits (box kinds have no view since spec 5, so their kind
    table is joined instead) plus one join for every aliquot.  Only the
    requested fields are merged, and a base column is never overwritten.
    """
    needed = [
        name
        for name in dict.fromkeys(extra_columns)
        if name not in FIND_BASE_COLUMNS
    ]
    if not results or not needed:
        return results

    # (object_type, id) -> the result row it belongs to; ids are unique per
    # object type, so a fetched row merges into exactly one hit.
    targets: dict[tuple[str, str], dict[str, Any]] = {}
    id_groups: dict[tuple[str, str], list[str]] = {}
    aliquot_ids: list[str] = []
    for row in results:
        object_type = str(row.get("object") or "")
        object_id = str(row.get("id") or "")
        targets[(object_type, object_id)] = row
        if object_type == "aliquot":
            aliquot_ids.append(object_id)
        elif object_type in ("entity", "stock", "box"):
            kind_name = str(row.get("kind") or "")
            if kind_name:
                id_groups.setdefault((object_type, kind_name), []).append(
                    object_id
                )

    statements: list[tuple[str, tuple[Any, ...]]] = []
    #: Object type each statement's rows belong to (they key ``targets``).
    groups: list[str] = []
    for (object_type, kind_name), object_ids in id_groups.items():
        kind = ledger.schema.kinds_for(object_type).get(kind_name)
        if kind is None:  # pragma: no cover - hits always come from the schema
            continue
        placeholders = ", ".join("%s" for _ in object_ids)
        if object_type == "box":
            # Spec 5 replaced v_box_<kind> with one view per box; its row shape
            # is the core box joined with the kind table (``c`` and ``k``).
            select = ", ".join(
                f"{expression} AS {_quote(name)}"
                for name, expression in box_kind_columns(kind).items()
            )
            source = box_kind_from(kind_name)
            id_column = f"c.{_quote('id')}"
        else:
            select = "*"
            source = _quote(f"v_{object_type}_{kind_name}")
            id_column = _quote("id")
        statements.append(
            (
                f"SELECT {select} FROM {source} "
                f"WHERE {id_column} IN ({placeholders})",
                tuple(object_ids),
            )
        )
        groups.append(object_type)
    if aliquot_ids:
        placeholders = ", ".join("%s" for _ in aliquot_ids)
        statements.append(
            (
                "SELECT "
                f"a.{_quote('id')} AS {_quote('id')}, "
                f"a.{_quote('stock_id')} AS {_quote('stock_id')}, "
                f"a.{_quote('seq')} AS {_quote('seq')}, "
                f"a.{_quote('box_id')} AS {_quote('box_id')}, "
                f"a.{_quote('slot')} AS {_quote('slot')}, "
                f"a.{_quote('quantity')} AS {_quote('quantity')}, "
                f"a.{_quote('unit')} AS {_quote('unit')}, "
                f"a.{_quote('label')} AS {_quote('label')}, "
                f"a.{_quote('created_at')} AS {_quote('created_at')}, "
                f"s.{_quote('notes')} AS {_quote('stock_notes')}, "
                f"a.{_quote('status')} AS {_quote('status')}, "
                f"s.{_quote('kind')} AS {_quote('stock_kind')}, "
                f"s.{_quote('entity_id')} AS {_quote('entity_id')}, "
                f"COALESCE(l.{_quote('location')}, l.{_quote('box_path')}) "
                f"AS {_quote('path')} "
                f"FROM {_quote('aliquot')} a "
                f"JOIN {_quote('stock')} s "
                f"ON s.{_quote('id')} = a.{_quote('stock_id')} "
                f"LEFT JOIN {_quote('v_aliquot_location')} l "
                f"ON l.{_quote('aliquot_id')} = a.{_quote('id')} "
                f"WHERE a.{_quote('id')} IN ({placeholders})",
                tuple(aliquot_ids),
            )
        )
        groups.append("aliquot")

    if not statements:
        return results
    fetched = ledger.driver.query_many(statements)
    for object_type, rows in zip(groups, fetched):
        for data in rows:
            target = targets.get((object_type, str(data.get("id"))))
            if target is None:  # pragma: no cover - defensive
                continue
            for name in needed:
                if name in FIND_BASE_COLUMNS or name in target:
                    continue
                if object_type == "aliquot" and name == "in_stock":
                    target[name] = status_is_in_stock(
                        ledger.schema, data.get("status")
                    )
                elif name in data:
                    target[name] = data[name]
    return results


def _annotate(row: dict[str, Any], rewrite: Rewrite) -> dict[str, Any]:
    """Mark one hit as produced by a rewrite rule (table and JSON shape)."""
    row["match"] = f"{row['match']} via {rewrite.rule}"
    row["rewrite"] = {"rule": rewrite.rule, "query": rewrite.query}
    return row


def _annotate_rewrite(
    hits: list[dict[str, Any]], rewrite: Rewrite
) -> list[dict[str, Any]]:
    """Annotate every hit of one successful rewrite fallback."""
    return [_annotate(row, rewrite) for row in hits]


def _merge_rewrites(
    original: list[dict[str, Any]],
    rewrites: Sequence[Rewrite],
    groups: Sequence[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Original hits, then every rule's hits in rule order (no duplicates).

    An object found by the original query and by a rewrite (or by two rules)
    keeps the entry it was seen with first, as the spec requires.  Ranks are
    numbered over the merged list; the per-row ``score`` still names the tier
    that matched.
    """
    merged = list(original)
    seen = {(str(row["object"]), str(row["id"])) for row in merged}
    for rewrite, hits in zip(rewrites, groups):
        for row in hits:
            key = (str(row["object"]), str(row["id"]))
            if key in seen:
                continue
            seen.add(key)
            merged.append(_annotate(row, rewrite))
    return _number(merged)


def _search_pass(
    ledger: Ledger,
    text: str,
    *,
    regex: bool,
    filters: tuple[Filter, ...],
    any_filters: tuple[Filter, ...] = (),
    available_only: bool = False,
) -> list[dict[str, Any]]:
    """Build, fetch and enrich one search; the hits are sorted but unranked."""
    return _search_many(
        ledger,
        [text],
        regex=regex,
        filters=filters,
        any_filters=any_filters,
        available_only=available_only,
    )[0]


def _search_many(
    ledger: Ledger,
    texts: Sequence[str],
    *,
    regex: bool,
    filters: tuple[Filter, ...],
    any_filters: tuple[Filter, ...] = (),
    available_only: bool = False,
) -> list[list[dict[str, Any]]]:
    """Search several literal queries in one batch; one hit list per query.

    The original query and every rewritten one ride in the same
    ``query_many`` batch, so the enrichment maps (identities, aliases,
    locations) are read once.  With one text this is exactly the pass behind
    :func:`search`; rewrites are only ever literal, so ``regex`` is never
    combined with more than one text.  ``filters`` is the AND group and
    ``any_filters`` the OR group; both narrow every hit.  ``available_only``
    narrows every hit list the same way :func:`search` does, without another
    query: its predicate comes from the batch's own rows.
    """
    batch = _ReadBatch()
    scopes: list[tuple[str, list[tuple[str, list[str], list[str], int]]]] = []
    for index, text in enumerate(texts):
        prefix = f"q{index}:" if len(texts) > 1 else ""
        scans = _add_search_statements(
            batch, ledger, text, regex=regex, prefix=prefix
        )
        scopes.append((prefix, scans))
    _add_filter_statements(batch, ledger, filters, any_filters)
    batch.add_enrichment()
    # No kind carries the filters (a combination no kind can express), so no
    # statement compiles their patterns: check them here, otherwise an invalid
    # pattern would silently match nothing.
    if (filters or any_filters) and not batch.filter_groups:
        validate_patterns(
            ledger.driver, filters, any_filters=any_filters, option="--where"
        )
    fetched = _fetch(
        ledger,
        batch,
        regex_query=texts[0] if regex else None,
        filters=filters,
        where_any=any_filters,
    )
    maps = _IdentityMaps(fetched, batch.positions, schema=ledger.schema)
    allowed = (
        _allowed_ids(fetched, batch.filter_groups)
        if filters or any_filters
        else None
    )
    return [
        _collect_hits(
            fetched,
            batch.positions,
            scans,
            maps,
            allowed,
            prefix=prefix,
            text=texts[index],
            regex=regex,
            available_only=available_only,
        )
        for index, (prefix, scans) in enumerate(scopes)
    ]


def _collect_hits(
    fetched: list[list[dict[str, Any]]],
    positions: Mapping[str, int],
    scans: Sequence[tuple[str, list[str], list[str], int]],
    maps: _IdentityMaps,
    allowed: set[tuple[str, str, str]] | None,
    *,
    prefix: str,
    text: str,
    regex: bool,
    available_only: bool = False,
) -> list[dict[str, Any]]:
    """Build the enriched, sorted hits of one search from its batch result."""
    needle = text.lower()
    regex_compiled: re.Pattern[str] | None = None
    if regex:
        try:
            regex_compiled = re.compile(text, re.IGNORECASE)
        except re.error:
            regex_compiled = None
    candidates: dict[tuple[str, str], dict[str, Any]] = {}

    def offer(
        object_type: str,
        object_id: str,
        *,
        kind: str | None,
        score: int,
        match: str,
        name: str | None = None,
        matched: Mapping[str, Any] | None = None,
    ) -> None:
        key = (object_type, object_id)
        current = candidates.get(key)
        if current is None:
            current = {
                "object": object_type,
                "kind": kind,
                "id": object_id,
                "name": name,
                "score": score,
                "match": match,
                "matched_fields": {},
                "_events": [],
            }
            candidates[key] = current
        else:
            if score > current["score"]:
                current["score"] = score
                current["match"] = match
            if current["kind"] is None and kind is not None:
                current["kind"] = kind
            if current["name"] is None and name is not None:
                current["name"] = name
        if matched:
            fields = current["matched_fields"]
            for col, val in matched.items():
                if col == "event":
                    msg = str(val)
                    if msg and msg not in current["_events"]:
                        current["_events"].append(msg)
                    fields["event"] = "; ".join(current["_events"])
                elif col not in fields:
                    fields[col] = val

    # 1. Ids (exact, or a regex match with -E).
    for object_type in ("entity", "stock", "aliquot", "box"):
        for row in fetched[positions[f"{prefix}id:{object_type}"]]:
            object_id = str(row["id"])
            offer(
                object_type,
                object_id,
                kind=str(row["kind"]),
                score=RANKS["id"],
                match="id",
                matched={"id": object_id},
            )

    # 2. Aliases: rank exact/prefix/contains literally; with -E every alias
    #    match is the alias tier.  The identity comes from the batched maps.
    for row in fetched[positions[f"{prefix}alias_hits"]]:
        object_type = str(row["object_type"])
        object_id = str(row["object_id"])
        found = maps.identity(object_type, object_id)
        if found is None:
            continue
        if regex:
            score, match = REGEX_RANKS["alias"], "alias"
        else:
            alias = str(row["alias"]).lower()
            if alias == needle:
                score, match = RANKS["alias"], "alias"
            elif alias.startswith(needle):
                score, match = RANKS["alias_prefix"], "alias"
            else:
                score, match = RANKS["alias_contains"], "alias"
        offer(
            object_type,
            object_id,
            kind=found[0],
            name=found[1],
            score=score,
            match=match,
            matched={
                "aliases": maps.aliases.get(
                    (object_type, object_id), [str(row["alias"])]
                )
            },
        )

    # 3. Name and kind string/text fields, one view per kind, plus aliquot events.
    for object_type, name_columns, text_columns, index in scans:
        for row in fetched[index]:
            if regex:
                matched_name = bool(row.get(_NAME_MARKER))
                score = REGEX_RANKS["name"] if matched_name else REGEX_RANKS["field"]
                match = "name" if matched_name else "field"
            else:
                score, match = _score_row(
                    row,
                    needle,
                    name_columns=name_columns,
                    text_columns=text_columns,
                )
                if score is None:
                    continue
            name = _first_text(row, name_columns)
            matched = _matched_columns(
                row,
                [*name_columns, *text_columns],
                needle=needle,
                regex=regex,
                regex_compiled=regex_compiled,
            )
            offer(
                object_type,
                str(row["id"]),
                kind=str(row["kind"]),
                name=name,
                score=score,
                match=match,
                matched=matched,
            )

    if allowed is not None:
        candidates = {
            key: candidate
            for key, candidate in candidates.items()
            if (
                candidate["object"],
                str(candidate["kind"]),
                candidate["id"],
            )
            in allowed
        }

    if available_only:
        candidates = {
            key: candidate
            for key, candidate in candidates.items()
            if maps.is_available(candidate["object"], candidate["id"])
        }

    if not candidates:
        return []
    return _enrich(fetched, candidates, maps)


def _filter_pass(
    ledger: Ledger,
    filters: tuple[Filter, ...],
    any_filters: tuple[Filter, ...] = (),
    *,
    available_only: bool = False,
) -> list[dict[str, Any]]:
    """List every object the filters match (the no-QUERY mode).

    ``available_only`` applies the same in-stock predicate as :func:`search`.
    """
    batch = _ReadBatch()
    _add_filter_statements(batch, ledger, filters, any_filters)
    batch.add_enrichment()
    # No kind carries the filters: nothing would compile their patterns.
    if not batch.filter_groups:
        validate_patterns(
            ledger.driver, filters, any_filters=any_filters, option="--where"
        )
    fetched = _fetch(
        ledger, batch, filters=filters, where_any=any_filters
    )
    maps = _IdentityMaps(fetched, batch.positions, schema=ledger.schema)
    candidates: dict[tuple[str, str], dict[str, Any]] = {}
    for object_type, kind_name, index in batch.filter_groups:
        for row in fetched[index]:
            object_id = str(row["id"])
            # The aliquot group carries no kind name (an aliquot has no kind
            # row); its query selects the owning stock's kind instead.
            row_kind = (
                str(row["kind"]) if object_type == "aliquot" else kind_name
            )
            candidates[(object_type, object_id)] = {
                "object": object_type,
                "kind": row_kind,
                "id": object_id,
                "name": None,
                "score": FILTER_SCORE,
                "match": FILTER_MATCH,
            }
    if available_only:
        candidates = {
            key: candidate
            for key, candidate in candidates.items()
            if maps.is_available(candidate["object"], candidate["id"])
        }
    if not candidates:
        return []
    return _enrich(fetched, candidates, maps)


def _allowed_ids(
    fetched: list[list[dict[str, Any]]],
    groups: Iterable[tuple[str, str, int]],
) -> set[tuple[str, str, str]]:
    """The ``(object_type, kind, id)`` triples the filters let through.

    An aliquot has no kind row, so its group carries an empty kind name and the
    query selects the owning stock's ``kind`` instead -- the same value
    :meth:`_IdentityMaps.identity` reports for an aliquot, which is what the
    candidates are keyed by.
    """
    allowed: set[tuple[str, str, str]] = set()
    for object_type, kind_name, index in groups:
        for row in fetched[index]:
            row_kind = (
                str(row["kind"]) if object_type == "aliquot" else kind_name
            )
            allowed.add((object_type, row_kind, str(row["id"])))
    return allowed


def _check_where_fields(
    ledger: Ledger, filters: tuple[Filter, ...], *, option: str = "--where"
) -> None:
    """Refuse a filter on a field no participating type can address.

    The valid set is the union of the core filter columns of entity, stock, box
    and aliquot and every field of every entity/stock/box kind; a *kind* that
    lacks one of the filtered fields still contributes nothing (see
    :func:`_add_filter_statements`), and so does an aliquot -- but a filter that
    *no* participating type can express is a usage error here instead of a
    silently empty result.  ``option`` names the group in the error
    (``--where`` or ``--where-any``).
    """
    if not filters:
        return
    valid: set[str] = set(_FIND_ALIQUOT_FIELDS)
    for object_type in ("entity", "stock", "box"):
        valid |= set(_CORE_FILTERS[object_type])
        for kind in ledger.schema.kinds_for(object_type).values():
            valid |= set(kind.fields)
    check_fields(filters, valid, option=option)


def _enrich(
    fetched: list[list[dict[str, Any]]],
    candidates: Mapping[tuple[str, str], dict[str, Any]],
    maps: _IdentityMaps,
) -> list[dict[str, Any]]:
    """Build the result rows (summary, location, aliases) from the batch."""
    results: list[dict[str, Any]] = []
    for key, candidate in candidates.items():
        object_type = candidate["object"]
        object_id = candidate["id"]
        kind_name = candidate["kind"]
        name = candidate["name"]
        if kind_name is None or (name is None and object_type in ("entity", "box")):
            found = maps.identity(object_type, object_id)
            if found is not None:
                kind_name = kind_name or found[0]
                if name is None:
                    name = found[1]
        kind_name = kind_name or ""

        entity_id: str | None = None
        stock_id: str | None = None
        status: str | None = None
        if object_type == "stock":
            entity_id = maps.stock_entities.get(object_id)
        elif object_type == "aliquot":
            stock_id = maps.aliquot_stocks.get(object_id)
            entity_id = maps.stock_entities.get(stock_id or "")
            status = maps.aliquot_statuses.get(object_id)

        if object_type == "box":
            kind_name = kind_name or maps.box_kinds.get(object_id, "")
            location = maps.box_paths.get(object_id, name or object_id)
        elif object_type == "aliquot":
            location = maps.aliquot_locations.get(object_id, "")
        elif object_type == "stock":
            location = ", ".join(
                sorted(set(maps.stock_locations.get(object_id, [])))
            )
        else:
            location = ", ".join(
                sorted(set(maps.entity_locations.get(object_id, [])))
            )

        row_data: dict[str, Any] = {
            "object": object_type,
            "kind": kind_name,
            "id": object_id,
            "name": name,
            "summary": _summary(
                object_type,
                kind_name,
                object_id,
                name,
                entity_id=entity_id,
                entity_names=maps.entity_names,
                stock_id=stock_id,
                status=status,
            ),
            "location": location,
            "aliases": maps.aliases.get(key, []),
            "match": candidate["match"],
            "score": candidate["score"],
        }
        matched_fields = candidate.get("matched_fields")
        if matched_fields:
            row_data["matched_fields"] = dict(matched_fields)
            if "event" in matched_fields:
                row_data["event"] = matched_fields["event"]
        results.append(row_data)

    results.sort(key=_result_key)
    return results


def _rank(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort and number the hits; ``find`` is where ranks are assigned."""
    results.sort(key=_result_key)
    return _number(results)


def _number(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Number already-ordered hits without re-sorting (rewrite merges)."""
    for index, row in enumerate(results, start=1):
        row["rank"] = index
    return results


def _result_key(row: Mapping[str, Any]) -> tuple[int, int, str, str]:
    """Score first, then the stable tie-break (object type, kind, id)."""
    return (
        -int(row["score"]),
        OBJECT_ORDER.get(str(row["object"]), 99),
        str(row["kind"]),
        str(row["id"]),
    )


def _regex_pattern(text: str) -> str:
    """``-E``'s query as a database regex, matched case-insensitively."""
    return "(?i)" + text


def _invalid_regex_message(query: str) -> str:
    """The usage error for a ``-E`` query the database refuses to compile."""
    return (
        f"invalid regex {query!r}: the pattern is not a valid regular expression"
    )


def _first_text(row: dict[str, Any], columns: list[str]) -> str | None:
    for column in columns:
        value = row.get(column)
        if value is not None and str(value).strip():
            return str(value)
    return None


def _matched_columns(
    row: dict[str, Any],
    columns: Sequence[str],
    *,
    needle: str,
    regex: bool,
    regex_compiled: re.Pattern[str] | None,
) -> dict[str, Any]:
    """Return every column in ``columns`` whose value in ``row`` matched."""
    matched: dict[str, Any] = {}
    for column in columns:
        value = row.get(column)
        if value is None:
            continue
        text = str(value)
        if regex:
            if regex_compiled is not None:
                if regex_compiled.search(text) is None:
                    continue
            elif len(columns) != 1:
                continue
        elif needle not in text.lower():
            continue
        matched[column] = value
    return matched


def _score_row(
    row: dict[str, Any],
    needle: str,
    *,
    name_columns: list[str],
    text_columns: list[str],
) -> tuple[int | None, str]:
    """Score one literal match, or ``(None, '')`` when it does not match."""
    names = [
        str(row[column]).lower()
        for column in name_columns
        if row.get(column) is not None
    ]
    if any(value == needle for value in names):
        return RANKS["name_exact"], "name"
    if any(value.startswith(needle) for value in names):
        return RANKS["name_prefix"], "name"
    if any(needle in value for value in names):
        return RANKS["name_contains"], "name"

    fields = [
        str(row[column]).lower()
        for column in text_columns
        if row.get(column) is not None
    ]
    if any(value == needle for value in fields):
        return RANKS["field_exact"], "field"
    if any(needle in value for value in fields):
        return RANKS["field_contains"], "field"
    return None, ""


def _summary(
    object_type: str,
    kind_name: str,
    object_id: str,
    name: str | None,
    *,
    entity_id: str | None,
    entity_names: dict[str, Any],
    stock_id: str | None,
    status: str | None,
) -> str:
    if object_type == "entity":
        return f"{kind_name} {name or object_id}"
    if object_type == "box":
        return f"{kind_name} {name or object_id}"
    if object_type == "stock":
        entity_name = entity_names.get(entity_id or "")
        suffix = f" of {entity_name}" if entity_name else ""
        return f"{kind_name} {object_id}{suffix}"
    suffix = f" ({status})" if status else ""
    return f"aliquot {object_id} of stock {stock_id or '?'}{suffix}"


def _alias_map(
    rows: list[dict[str, Any]],
) -> dict[tuple[str, str], list[str]]:
    """Aliases per ``(object_type, object_id)`` from the fetched alias rows."""
    aliases: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        key = (str(row["object_type"]), str(row["object_id"]))
        aliases.setdefault(key, []).append(str(row["alias"]))
    return aliases


def _locations(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, str]]:
    """Locations grouped by entity, by stock, and by aliquot (fetched rows)."""
    by_entity: dict[str, list[str]] = {}
    by_stock: dict[str, list[str]] = {}
    by_aliquot: dict[str, str] = {}
    for row in rows:
        location = row.get("location")
        if not location:
            continue
        text = str(location)
        aliquot_id = str(row["aliquot_id"])
        stock_id = str(row["stock_id"])
        entity_id = str(row["entity_id"])
        by_aliquot[aliquot_id] = text
        by_stock.setdefault(stock_id, []).append(text)
        by_entity.setdefault(entity_id, []).append(text)
    return by_entity, by_stock, by_aliquot
