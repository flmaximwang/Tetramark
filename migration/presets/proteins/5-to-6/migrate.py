"""proteins 5 -> 6: rename the stock kind ``protein_prep`` to ``protein_solution``.

Proteins preset version 6 renames the liquid protein stock kind from
``protein_prep`` to ``protein_solution`` (matching ``protein_lyophilized`` by
describing the physical form rather than the workflow step) and updates rule
``MB03`` to query ``stock_protein_solution``.  Nothing in ``protein_construct``,
``protein_lyophilized``, or the stock fields changes.

The step therefore:

* places the **frozen proteins v6** copy shipped next to this file over
  ``<ledger>/presets/proteins.yaml`` **before** the runner opens the ledger
  (files are not Dolt content; ``presets/`` only ever holds the current version,
  so a later bump must not change what this step installs),
* applies the diff plan with the explicit rename map from ``renames.yaml``
  (``stock_protein_prep`` → ``stock_protein_solution``, ``stock.kind``
  discriminator update, constraints, and regenerated views); any destructive
  step beyond the rename is refused before anything is written,
* bumps ``preset_versions.proteins`` to 6 and the fingerprint, and regenerates
  the derived ``dolt_tests`` (updating ``MB03``) in one commit:
  ``migrate(ledger): proteins 5 -> 6``.

Run it by hand::

    uv run migration/presets/proteins/5-to-6/migrate.py --ledger PATH [--branch B] [--dry-run]
"""

from __future__ import annotations

import sys
from pathlib import Path

from tetramark.core.ledger import META_SPEC_VERSION, Ledger
from tetramark.errors import LedgerError
from tetramark.migrate import (
    MigrationError,
    MigrationStep,
    load_renames,
    preset_args,
    restore_files,
    run,
    vendor_preset_files,
)
from tetramark.schema.ddl import view_statements
from tetramark.schema.diff import build_plan
from tetramark.schema.loader import load_ledger_schema
from tetramark.schema.model import EffectiveSchema

#: Minimum spec format this step runs under (v6 belongs to the spec-6+ closure).
REQUIRED_SPEC = 6

PRESET = "proteins"
TO_VERSION = 6

#: The base counter of the closure this step's target schema belongs to.
BASE_VERSION = 6

OLD_KIND = "protein_prep"
NEW_KIND = "protein_solution"

#: The frozen proteins v6 content this step installs.
FROZEN_PROTEINS = Path(__file__).with_name("proteins-6.yaml")

#: Explicit rename map consumed by ``tetramark.schema.diff.build_plan``.
RENAMES = Path(__file__).with_name("renames.yaml")


def _refuse(message: str) -> LedgerError:
    return LedgerError(
        "refusing to migrate proteins 5 -> 6: " + message + " nothing was written."
    )


def _target_schema(ledger: Ledger) -> EffectiveSchema:
    """Reload the ledger's own schema under the fixed status model."""
    _config, schema = load_ledger_schema(ledger.path)
    return schema


def _require_ready(ledger: Ledger, schema: EffectiveSchema) -> None:
    """The ledger must be spec 6+, base 6, and carry the v6 proteins copy."""
    raw = ledger.meta.get(META_SPEC_VERSION)
    try:
        current = int(str(raw).strip())
    except (TypeError, ValueError):
        current = 0
    if current < REQUIRED_SPEC:
        raise LedgerError(
            f"refusing to migrate proteins 5 -> 6: ledger {ledger.name!r} is at "
            f"spec_version {current}, but the v6 preset belongs to spec "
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
            f"{TO_VERSION}; the frozen proteins-6.yaml next to migrate.py was "
            "not placed over <ledger>/presets/proteins.yaml."
        )
    if NEW_KIND not in schema.kinds:
        raise _refuse(
            f"the loaded schema has no {NEW_KIND!r} stock kind, so it is not "
            "the v6 proteins target content."
        )
    if OLD_KIND in schema.kinds:
        raise _refuse(
            f"the loaded schema still defines the old {OLD_KIND!r} stock kind "
            "(probably a local kinds/ file), so the rename target is ambiguous."
        )


def plan(ledger: Ledger) -> list[str]:
    """Refuse an unprepared ledger, else apply the rename plan."""
    schema = _target_schema(ledger)
    _require_ready(ledger, schema)
    renames = load_renames(RENAMES)
    schema_plan = build_plan(
        ledger.driver,
        schema,
        ledger_name=ledger.name,
        renames=renames,
    )
    if schema_plan.destructive:
        lines = [
            f"  {index}. [{step.tag}] {step.action} {step.name}: {step.sql}"
            for index, step in enumerate(schema_plan.steps)
            if step.destructive
        ]
        raise LedgerError(
            "refusing to migrate proteins 5 -> 6: the diff plan has destructive "
            "step(s) beyond the protein_prep -> protein_solution rename that "
            "would drop or change existing schema or data:\n"
            + "\n".join(lines)
            + "\nNothing was written. This step only renames protein_prep to "
            "protein_solution; fix the ledger's local schema first."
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
    from_version=5,
    plan=plan,
    schema=_target_schema,
    reopened_schema=reopened_schema,
    description=(
        "place the proteins v6 preset copy (stock kind protein_prep renamed to "
        "protein_solution and MB03 updated), apply the rename plan from "
        "renames.yaml, and bump preset_versions.proteins"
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
