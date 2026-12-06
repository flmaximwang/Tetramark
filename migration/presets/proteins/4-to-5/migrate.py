"""proteins 4 -> 5: add the ``protein_lyophilized`` stock kind and rules MB06-MB08.

Proteins preset version 5 adds a second stock kind ``protein_lyophilized`` under
``protein_construct`` to track lyophilized protein powder (both in-house
freeze-dried preparations and commercial recombinant protein powders), together
with validation rules ``MB06`` (purity_pct in (0, 100]), ``MB07``
(expires_on >= lyophilized_on), and ``MB08`` (original_protein_conc_mg_ml > 0).
Per-tube dry mass lives in the core ``aliquot`` ``quantity`` + ``unit``
(e.g. ``mg``, ``ug``), and lyophilization / reconstitution lineage uses the
core ``stock.parent_stock_id`` and ``stock.source_aliquot_id`` columns.

Nothing in ``protein_construct`` or ``protein_prep`` changes.  The migration is
purely additive:

* places the **frozen proteins v5** copy shipped next to this file over
  ``<ledger>/presets/proteins.yaml`` **before** the runner opens the ledger
  (files are not Dolt content; ``presets/`` only ever holds the current version,
  so a later bump must not change what this step installs),
* applies the **additive** diff plan (``stock_protein_lyophilized`` table and
  ``v_stock_protein_lyophilized`` view); any destructive step is refused before
  anything is written,
* bumps ``preset_versions.proteins`` to 5 and the fingerprint, and regenerates
  the derived ``dolt_tests`` (adding ``MB06``, ``MB07``, ``MB08``) in one
  commit: ``migrate(ledger): proteins 4 -> 5``.

Run it by hand::

    uv run migration/presets/proteins/4-to-5/migrate.py --ledger PATH [--branch B] [--dry-run]
"""

from __future__ import annotations

import sys
from pathlib import Path

from tetramark.core.ledger import META_SPEC_VERSION, Ledger
from tetramark.errors import LedgerError
from tetramark.migrate import (
    MigrationError,
    MigrationStep,
    preset_args,
    restore_files,
    run,
    vendor_preset_files,
)
from tetramark.schema.ddl import view_statements
from tetramark.schema.diff import build_plan
from tetramark.schema.loader import load_ledger_schema
from tetramark.schema.model import EffectiveSchema

#: Minimum spec format this step runs under (v5 belongs to the spec-6+ closure).
REQUIRED_SPEC = 6

PRESET = "proteins"
TO_VERSION = 5

#: The base counter of the closure this step's target schema belongs to.
BASE_VERSION = 6

#: The frozen proteins v5 content this step installs.
FROZEN_PROTEINS = Path(__file__).with_name("proteins-5.yaml")


def _refuse(message: str) -> LedgerError:
    return LedgerError(
        "refusing to migrate proteins 4 -> 5: " + message + " nothing was written."
    )


def _target_schema(ledger: Ledger) -> EffectiveSchema:
    """Reload the ledger's own schema under the fixed status model."""
    _config, schema = load_ledger_schema(ledger.path)
    return schema


def _require_ready(ledger: Ledger, schema: EffectiveSchema) -> None:
    """The ledger must be spec 6+, base 6, and carry the v5 proteins copy."""
    raw = ledger.meta.get(META_SPEC_VERSION)
    try:
        current = int(str(raw).strip())
    except (TypeError, ValueError):
        current = 0
    if current < REQUIRED_SPEC:
        raise LedgerError(
            f"refusing to migrate proteins 4 -> 5: ledger {ledger.name!r} is at "
            f"spec_version {current}, but the v5 preset belongs to spec "
            f"{REQUIRED_SPEC} or newer. Run migration/spec/5-to-6/README.md first; "
            "nothing was written."
        )
    loaded = schema.preset_versions
    if loaded.get("base") != BASE_VERSION:
        raise _refuse(
            f"the loaded base copy is version {loaded.get('base')!r}, expected "
            f"{BASE_VERSION}; upgrade the base preset first "
            "(migration/presets/base/5-to-6/README.md)."
        )
    version = loaded.get(PRESET)
    if version != TO_VERSION:
        raise _refuse(
            f"the loaded proteins copy is version {version!r}, expected "
            f"{TO_VERSION}; the frozen proteins-5.yaml next to migrate.py was "
            "not placed over <ledger>/presets/proteins.yaml."
        )
    if "protein_lyophilized" not in schema.kinds:
        raise _refuse(
            "the loaded schema has no protein_lyophilized kind, so it is not "
            "the v5 proteins target content."
        )
    rule_ids = {rule.id for rule in schema.rules}
    missing_rules = sorted({"MB06", "MB07", "MB08"} - rule_ids)
    if missing_rules:
        raise _refuse(
            f"the loaded proteins copy is missing expected rule(s) "
            f"{', '.join(missing_rules)}, so it is not the v5 target content."
        )


def plan(ledger: Ledger) -> list[str]:
    """Refuse an unprepared ledger, else apply the additive protein_lyophilized DDL."""
    schema = _target_schema(ledger)
    _require_ready(ledger, schema)
    schema_plan = build_plan(ledger.driver, schema, ledger_name=ledger.name)
    if schema_plan.destructive:
        lines = [
            f"  {index}. [{step.tag}] {step.action} {step.name}: {step.sql}"
            for index, step in enumerate(schema_plan.steps)
            if step.destructive
        ]
        raise LedgerError(
            "refusing to migrate proteins 4 -> 5: the diff plan has destructive "
            "step(s) that would drop or change existing schema or data:\n"
            + "\n".join(lines)
            + "\nNothing was written. This step only adds protein_lyophilized "
            "(and recreates views); fix the ledger's local schema first."
        )
    statements = [statement.sql for statement in schema_plan.steps]
    if statements:
        return statements
    views = view_statements(schema)
    return [f"DROP VIEW IF EXISTS `{statement.name}`" for statement in views] + [
        statement.sql for statement in views
    ]


def reopened_schema(ledger: Ledger) -> EffectiveSchema:
    """The schema the ledger opens with from its own (placed) copy."""
    _config, schema = load_ledger_schema(ledger.path)
    return schema


step = MigrationStep(
    kind="preset",
    preset=PRESET,
    from_version=4,
    plan=plan,
    schema=_target_schema,
    reopened_schema=reopened_schema,
    description=(
        "place the proteins v5 preset copy (protein_lyophilized stock kind and "
        "rules MB06-MB08), apply the additive diff that creates "
        "stock_protein_lyophilized and v_stock_protein_lyophilized, and bump "
        "preset_versions.proteins"
    ),
)


def main(argv: list[str] | None = None) -> None:
    """Place the frozen proteins copy, then run the shared one-commit step."""
    arguments = preset_args(argv)
    saved = vendor_preset_files(arguments.ledger, {PRESET: FROZEN_PROTEINS})
    try:
        run(
            step,
            ledger_path=arguments.ledger,
            branch=arguments.branch,
            dry_run=arguments.dry_run,
        )
    except MigrationError:
        # A commit may exist and the DDL may be partial; the placed copy is the
        # target content a retry needs, so keep it.
        raise SystemExit(1)
    except LedgerError as error:
        restore_files(saved)
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(error.exit_code)
    else:
        if arguments.dry_run:
            restore_files(saved)


if __name__ == "__main__":
    main()
