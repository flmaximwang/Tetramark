"""Multi-step upgrade chains across migration steps.
"""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger

from ._helpers import (
    base_args,
    run_python,
    column_names,
    table_names,
    tm_check,
    SPEC_3_TO_4,
    MOLBIO_2_TO_3,
    BASE_2_TO_3,
    CELL_CULTURE_1_TO_2,
    MOLBIO_V3_VERSIONS,
    molbio_v2_ledger,
    seed_molbio_v2,
    molbio_row_counts,
    downgrade_to_spec3,
    SPEC_4_TO_5,
    BASE_3_TO_4,
)


def test_spec_3_to_4_then_molbio_2_to_3_is_the_zsqlab10_path(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """The real wave-11 ordering for a spec-3 molbio-v2 ledger, on a test copy.

    ``spec/3-to-4`` -> ``spec/4-to-5`` -> the preset steps (``base/2-to-3``,
    ``molbio/2-to-3``, ``cell_culture/1-to-2``) -> ``base/3-to-4`` last.  No row
    is lost, every kind table survives, the box kind is renamed to ``grid8x12``,
    the counters reach spec 5 / base 4 and ``tm check`` is clean afterwards.
    """
    ledger = molbio_v2_ledger(
        embedded_ledger_factory, tmp_path / "molbio-v2-presets", name="zsqlab10"
    )
    seed_molbio_v2(ledger)
    counts_before = molbio_row_counts(ledger)
    downgrade_to_spec3(ledger)
    assert ledger.meta["spec_version"] == "3"

    steps = (
        (SPEC_3_TO_4, "migrate(ledger): spec 3 -> 4"),
        (SPEC_4_TO_5, "migrate(ledger): spec 4 -> 5"),
        (BASE_2_TO_3, "migrate(ledger): base 2 -> 3"),
        (MOLBIO_2_TO_3, "migrate(ledger): molbio 2 -> 3"),
        (CELL_CULTURE_1_TO_2, "migrate(ledger): cell_culture 1 -> 2"),
        (BASE_3_TO_4, "migrate(ledger): base 3 -> 4"),
    )
    for script, message in steps:
        result = run_python(script, "--ledger", str(ledger.path), env=script_env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert message in result.stdout, result.stdout

    reopened = open_ledger(ledger.path)
    try:
        assert reopened.meta["spec_version"] == "5"
        expected_versions = {
            **MOLBIO_V3_VERSIONS,
            "base": 4,
            "cell_culture": 2,
        }
        assert json.loads(reopened.meta["preset_versions"]) == expected_versions
        assert reopened.schema.preset_versions == expected_versions
        assert reopened.check_fingerprint(warn=False) is True
        assert molbio_row_counts(reopened) == counts_before
        tables = table_names(reopened)
        assert {"entity_oligo", "stock_oligo_stock"} <= tables
        assert "box_grid8x12" in tables
        assert "box_grid96" not in tables
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()


def test_molbio_v3_ledger_upgrades_to_cellbio_era(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """The documented order: molbio 2 -> 3, base 2 -> 3, then cell_culture 1 -> 2."""
    ledger = molbio_v2_ledger(
        embedded_ledger_factory, tmp_path / "molbio-v2-presets", name="chain28"
    )
    seed_molbio_v2(ledger)
    counts_before = molbio_row_counts(ledger)

    for script, message in (
        (MOLBIO_2_TO_3, "migrate(ledger): molbio 2 -> 3"),
        (BASE_2_TO_3, "migrate(ledger): base 2 -> 3"),
        (CELL_CULTURE_1_TO_2, "migrate(ledger): cell_culture 1 -> 2"),
    ):
        result = run_python(script, "--ledger", str(ledger.path), env=script_env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert message in result.stdout

    reopened = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        assert json.loads(reopened.meta["preset_versions"]) == {
            "bacteria": 1,
            "base": 3,
            "cell_culture": 2,
            "molbio": 3,
            "nucleic_acids": 1,
            "proteins": 1,
        }
        assert reopened.check_fingerprint(warn=False) is True
        assert molbio_row_counts(reopened) == counts_before
        assert {"stock_cell_biosample", "v_stock_cell_biosample", "box_incubator"} <= (
            table_names(reopened)
        )
        assert "mycoplasma" in column_names(reopened, "stock_cell_vial")
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()
