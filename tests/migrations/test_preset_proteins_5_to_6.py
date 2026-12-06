"""migration/presets/proteins/5-to-6: rename protein_prep -> protein_solution.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger
from tetramark.schema.tests_gen import run_check

from conftest import REPO_PRESETS

from ._helpers import (
    PROTEINS_5_TO_6,
    PROTEINS_6,
    PROTEINS_V5_VERSIONS,
    assert_fingerprint_refreshed,
    base_args,
    commit_count,
    commit_message,
    head,
    run_python,
    tags,
    tm_check,
    write_proteins_v5_presets,
)


@pytest.mark.fast
def test_proteins_5_to_6_frozen_copy_matches_repo_preset() -> None:
    """The frozen proteins-6.yaml shipped with 5-to-6 matches presets/proteins.yaml."""
    assert PROTEINS_6.read_bytes() == (REPO_PRESETS / "proteins.yaml").read_bytes()


def test_proteins_5_to_6_renames_protein_prep_to_protein_solution(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Tetramark-cfk: dry-run, one-commit rename preserving rows/aliquots/lineage, re-run refusal."""
    ledger = embedded_ledger_factory(
        [write_proteins_v5_presets(tmp_path / "proteins-v5-presets")],
        name="proteins-v5",
        real_init=True,
    )
    assert ledger.schema.preset_versions == PROTEINS_V5_VERSIONS
    assert json.loads(ledger.meta["preset_versions"]) == PROTEINS_V5_VERSIONS

    construct = ledger.entities.add(
        "protein_construct",
        name="GFP-His6",
        values={"sequence": "MSKGEELFTG", "molecular_weight_da": 27000.0},
    )
    ledger.boxes.add("freezer", "M80")
    prep = ledger.stocks.add(
        "protein_prep",
        entity=construct["id"],
        values={
            "concentration_mg_ml": "2.500",
            "buffer": "PBS pH 7.4",
            "purification_id": "PUR-01",
            "purity_pct": "95.00",
        },
        aliquots=2,
        box="M80",
        quantity=500,
        unit="uL",
    )
    lyo = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        parent=prep["id"],
        values={"original_protein_conc_mg_ml": "2.500"},
        aliquots=1,
        box="M80",
        quantity=5,
        unit="mg",
    )

    copies_before = {
        name: (ledger.path / "presets" / f"{name}.yaml").read_bytes()
        for name in PROTEINS_V5_VERSIONS
    }
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- dry run writes nothing and restores presets/proteins.yaml ---------
    dry = run_python(
        PROTEINS_5_TO_6, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: proteins 5 -> 6" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-proteins-5'" in dry.stdout
    assert "stock_protein_solution" in dry.stdout
    assert '"proteins": 6' in dry.stdout
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / f"{name}.yaml").read_bytes() == data, name

    # -- apply: exactly one commit ----------------------------------------
    applied = run_python(PROTEINS_5_TO_6, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): proteins 5 -> 6" in applied.stdout

    reopened = open_ledger(ledger.path)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert json.loads(reopened.meta["preset_versions"]) == {
            **PROTEINS_V5_VERSIONS,
            "proteins": 6,
        }
        assert (reopened.path / "presets" / "proteins.yaml").read_bytes() == (
            PROTEINS_6.read_bytes()
        )
        assert commit_count(reopened) == commits_before + 1
        assert tags(reopened) == {"pre-migrate-proteins-5": head_before}
        assert commit_message(reopened, head(reopened)) == (
            "migrate(ledger): proteins 5 -> 6"
        )

        # Existing stock row is preserved under the new kind with all fields/aliquots/lineage.
        migrated = reopened.stocks.show(prep["id"])
        assert migrated["kind"] == "protein_solution"
        assert str(migrated["concentration_mg_ml"]) == "2.500"
        assert migrated["buffer"] == "PBS pH 7.4"
        assert migrated["purification_id"] == "PUR-01"
        assert len(migrated["aliquots"]) == 2
        assert reopened.stocks.show(lyo["id"])["parent_stock_id"] == prep["id"]

        # New protein_solution stocks can be added immediately.
        added = reopened.stocks.add(
            "protein_solution",
            entity=construct["id"],
            parent=lyo["id"],
            values={"concentration_mg_ml": "1.250", "buffer": "TBS"},
            aliquots=1,
            box="M80",
            quantity=100,
            unit="uL",
        )
        assert added["kind"] == "protein_solution"

        report = run_check(reopened.driver, reopened.schema)
        assert report.passed, [result.name for result in report.failures]
        assert "rule_MB03" in {result.name for result in report.results}
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses the counter ---------------------------------
    again = run_python(PROTEINS_5_TO_6, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[proteins] 6, expected 5" in (
        again.stdout + again.stderr
    )
