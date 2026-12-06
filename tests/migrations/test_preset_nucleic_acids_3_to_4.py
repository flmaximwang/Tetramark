"""migration/presets/nucleic_acids/3-to-4: rename plasmid_prep -> plasmid_solution.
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
    NUCLEIC_ACIDS_3_TO_4,
    NUCLEIC_ACIDS_4,
    NUCLEIC_ACIDS_V3_VERSIONS,
    assert_fingerprint_refreshed,
    base_args,
    commit_count,
    commit_message,
    head,
    run_python,
    tags,
    tm_check,
    write_nucleic_acids_v3_presets,
)


@pytest.mark.fast
def test_nucleic_acids_3_to_4_frozen_copy_matches_repo_preset() -> None:
    """The frozen nucleic_acids-4.yaml shipped with 3-to-4 matches presets/nucleic_acids.yaml."""
    assert (
        NUCLEIC_ACIDS_4.read_bytes()
        == (REPO_PRESETS / "nucleic_acids.yaml").read_bytes()
    )


def test_nucleic_acids_3_to_4_renames_plasmid_prep_to_plasmid_solution(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Tetramark-cfk: dry-run, one-commit rename preserving rows/aliquots, re-run refusal."""
    ledger = embedded_ledger_factory(
        [write_nucleic_acids_v3_presets(tmp_path / "nucleic-acids-v3-presets")],
        name="nucleic-acids-v3",
        real_init=True,
    )
    assert ledger.schema.preset_versions == NUCLEIC_ACIDS_V3_VERSIONS
    assert json.loads(ledger.meta["preset_versions"]) == NUCLEIC_ACIDS_V3_VERSIONS

    plasmid = ledger.entities.add(
        "plasmid",
        name="pET28a-GFP",
        values={"sequence": "ATGCGTACGT", "resistance": "kan"},
    )
    ledger.boxes.add("freezer", "M20")
    prep = ledger.stocks.add(
        "plasmid_prep",
        entity=plasmid["id"],
        values={
            "concentration_ng_ul": "185.50",
            "prep_method": "miniprep",
            "elution_buffer": "EB",
        },
        aliquots=2,
        box="M20",
        quantity=50,
        unit="uL",
    )

    copies_before = {
        name: (ledger.path / "presets" / f"{name}.yaml").read_bytes()
        for name in NUCLEIC_ACIDS_V3_VERSIONS
    }
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- dry run writes nothing and restores presets/nucleic_acids.yaml ----
    dry = run_python(
        NUCLEIC_ACIDS_3_TO_4,
        "--ledger",
        str(ledger.path),
        "--dry-run",
        env=script_env,
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: nucleic_acids 3 -> 4" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-nucleic_acids-3'" in dry.stdout
    assert "stock_plasmid_solution" in dry.stdout
    assert '"nucleic_acids": 4' in dry.stdout
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / f"{name}.yaml").read_bytes() == data, name

    # -- apply: exactly one commit ----------------------------------------
    applied = run_python(
        NUCLEIC_ACIDS_3_TO_4, "--ledger", str(ledger.path), env=script_env
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): nucleic_acids 3 -> 4" in applied.stdout

    reopened = open_ledger(ledger.path)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert json.loads(reopened.meta["preset_versions"]) == {
            **NUCLEIC_ACIDS_V3_VERSIONS,
            "nucleic_acids": 4,
        }
        assert (reopened.path / "presets" / "nucleic_acids.yaml").read_bytes() == (
            NUCLEIC_ACIDS_4.read_bytes()
        )
        assert commit_count(reopened) == commits_before + 1
        assert tags(reopened) == {"pre-migrate-nucleic_acids-3": head_before}
        assert commit_message(reopened, head(reopened)) == (
            "migrate(ledger): nucleic_acids 3 -> 4"
        )

        # Existing stock row is preserved under the new kind with all fields and aliquots.
        migrated = reopened.stocks.show(prep["id"])
        assert migrated["kind"] == "plasmid_solution"
        assert str(migrated["concentration_ng_ul"]) == "185.50"
        assert migrated["prep_method"] == "miniprep"
        assert migrated["elution_buffer"] == "EB"
        assert len(migrated["aliquots"]) == 2

        # New plasmid_solution stocks can be added immediately.
        added = reopened.stocks.add(
            "plasmid_solution",
            entity=plasmid["id"],
            values={"concentration_ng_ul": "420.00", "prep_method": "midiprep"},
            aliquots=1,
            box="M20",
            quantity=100,
            unit="uL",
        )
        assert added["kind"] == "plasmid_solution"

        report = run_check(reopened.driver, reopened.schema)
        assert report.passed, [result.name for result in report.failures]
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses the counter ---------------------------------
    again = run_python(
        NUCLEIC_ACIDS_3_TO_4, "--ledger", str(ledger.path), env=script_env
    )
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[nucleic_acids] 4, expected 3" in (
        again.stdout + again.stderr
    )
