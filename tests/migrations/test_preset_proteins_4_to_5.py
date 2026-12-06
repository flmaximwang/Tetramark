"""migration/presets/proteins/4-to-5: protein_lyophilized and rules MB06-MB08.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger
from tetramark.schema.tests_gen import run_check

from ._helpers import (
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    tm_check,
    assert_fingerprint_refreshed,
    PROTEINS_4_TO_5,
    PROTEINS_5,
    PROTEINS_V4_VERSIONS,
    write_proteins_v4_presets,
)


@pytest.mark.fast
def test_proteins_4_to_5_frozen_copy_is_v5() -> None:
    """The frozen proteins-5.yaml shipped with 4-to-5 stays pinned at v5."""
    doc = yaml.safe_load(PROTEINS_5.read_text(encoding="utf-8"))
    assert doc["preset"] == "proteins"
    assert doc["version"] == 5
    assert set(doc["kinds"]) == {
        "protein_construct",
        "protein_prep",
        "protein_lyophilized",
    }


def test_proteins_4_to_5_adds_protein_lyophilized_and_rules(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Tetramark-5l9: dry-run, one-commit apply, post-migration stock, and re-run refusal."""
    ledger = embedded_ledger_factory(
        [write_proteins_v4_presets(tmp_path / "proteins-v4-presets")],
        name="proteins-v4",
        real_init=True,
    )
    assert ledger.schema.preset_versions == PROTEINS_V4_VERSIONS
    assert json.loads(ledger.meta["preset_versions"]) == PROTEINS_V4_VERSIONS

    construct = ledger.entities.add(
        "protein_construct",
        name="GFP-His6",
        values={"sequence": "MSKGEELFTG", "molecular_weight_da": 27000.0},
    )
    ledger.boxes.add("freezer", "M80")
    prep = ledger.stocks.add(
        "protein_prep",
        entity=construct["id"],
        values={"concentration_mg_ml": "2.500", "buffer": "PBS pH 7.4"},
        aliquots=1,
        box="M80",
        quantity=500,
        unit="uL",
    )

    copies_before = {
        name: (ledger.path / "presets" / f"{name}.yaml").read_bytes()
        for name in PROTEINS_V4_VERSIONS
    }
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- dry run writes nothing and restores presets/proteins.yaml ---------
    dry = run_python(
        PROTEINS_4_TO_5, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: proteins 4 -> 5" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-proteins-4'" in dry.stdout
    assert "stock_protein_lyophilized" in dry.stdout
    assert '"proteins": 5' in dry.stdout
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / f"{name}.yaml").read_bytes() == data, name

    # -- apply: exactly one commit ----------------------------------------
    applied = run_python(PROTEINS_4_TO_5, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): proteins 4 -> 5" in applied.stdout

    reopened = open_ledger(ledger.path)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert json.loads(reopened.meta["preset_versions"]) == {
            **PROTEINS_V4_VERSIONS,
            "proteins": 5,
        }
        assert (reopened.path / "presets" / "proteins.yaml").read_bytes() == (
            PROTEINS_5.read_bytes()
        )
        assert commit_count(reopened) == commits_before + 1
        assert tags(reopened) == {"pre-migrate-proteins-4": head_before}
        assert commit_message(reopened, head(reopened)) == (
            "migrate(ledger): proteins 4 -> 5"
        )

        # Post-migration: protein_lyophilized is immediately usable with mass units.
        lyo = reopened.stocks.add(
            "protein_lyophilized",
            entity=construct["id"],
            parent=prep["id"],
            values={
                "original_protein_conc_mg_ml": "2.500",
                "formulation": "PBS pH 7.4, 5% trehalose",
                "reconstitution_solvent": "ddH2O",
                "lyophilized_on": "2026-04-01",
            },
            aliquots=1,
            box="M80",
            quantity=5,
            unit="mg",
        )
        assert lyo["kind"] == "protein_lyophilized"

        report = run_check(reopened.driver, reopened.schema)
        assert report.passed, [result.name for result in report.failures]
        assert {"rule_MB06", "rule_MB07", "rule_MB08"} <= {
            result.name for result in report.results
        }
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses the counter ---------------------------------
    again = run_python(PROTEINS_4_TO_5, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[proteins] 5, expected 4" in (
        again.stdout + again.stderr
    )
