"""migration/presets/cell_culture/1-to-2: vial fields and the cell_biosample kind.
"""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger

from ._helpers import (
    BASE_V3,
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    table_names,
    row_count,
    tm_check,
    assert_fingerprint_refreshed,
    CELL_CULTURE_1_TO_2,
    CELL_CULTURE_V1,
    CELL_CULTURE_V2,
    molbio_v2_ledger,
    cell_culture_v1_ledger,
)


def test_cell_culture_1_to_2_adds_the_vial_fields_and_the_cell_biosample_kind(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Ticket 28: content-only, one commit, tagged, dry-run safe, additive."""
    ledger = cell_culture_v1_ledger(
        embedded_ledger_factory, tmp_path / "cell-culture-v1-presets"
    )
    line = ledger.entities.add(
        "cell_line", name="HEK293T", values={"species": "Homo sapiens"}
    )
    # Spec 5: an in-stock vial is placed; one freezer holds both seed stocks.
    ledger.boxes.add("freezer", "CRYO-SEED")
    vial = ledger.stocks.add(
        "cell_vial",
        entity=line["id"],
        values={"passage": 7, "medium": "DMEM + 10% FBS", "dmso_pct": 10},
        aliquots=1,
        box="CRYO-SEED",
        quantity=1,
        unit="vial",
    )
    ledger.stocks.add(
        "cell_pellet",
        entity=line["id"],
        values={"cell_count": 2_000_000, "passage": 7},
        aliquots=1,
        box="CRYO-SEED",
        quantity=1,
        unit="pellet",
    )
    assert column_names(ledger, "stock_cell_vial") == {
        "id",
        "kind",
        "passage",
        "medium",
        "freezing_medium",
        "cells_per_vial",
        "dmso_pct",
    }
    assert "stock_cell_biosample" not in table_names(ledger)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    copy_before = (ledger.path / "presets" / "cell_culture.yaml").read_bytes()
    assert copy_before == CELL_CULTURE_V1.read_bytes()

    # -- dry run: the additive DDL, the tag and the counter; no writes ------
    dry = run_python(
        CELL_CULTURE_1_TO_2, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    out = dry.stdout
    assert "migration: cell_culture 1 -> 2" in out
    assert "CALL DOLT_TAG('pre-migrate-cell_culture-1'" in out
    assert "ALTER TABLE `stock_cell_vial` ADD COLUMN `selection`" in out
    assert "ALTER TABLE `stock_cell_vial` ADD COLUMN `mycoplasma`" in out
    assert "ADD COLUMN `mycoplasma_tested_on`" in out
    assert "CREATE TABLE `stock_cell_biosample`" in out
    assert '"cell_culture": 2' in out
    assert "dolt tests: replace with" in out
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    assert "stock_cell_biosample" not in table_names(ledger)
    assert (ledger.path / "presets" / "cell_culture.yaml").read_bytes() == copy_before

    # -- apply: one commit, every row kept, the new objects usable ---------
    applied = run_python(CELL_CULTURE_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "committed" in applied.stdout
    assert "migrate(ledger): cell_culture 1 -> 2" in applied.stdout

    reopened = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert json.loads(reopened.meta["preset_versions"]) == {
            "base": 3,
            "cell_culture": 2,
            "nucleic_acids": 1,
            "proteins": 1,
        }
        head_after_migration = head(reopened)
        # The frozen v2 content is what the ledger now carries, byte for byte;
        # base stays the frozen v3 (the repository copy is v4 since spec 5).
        assert (reopened.path / "presets" / "cell_culture.yaml").read_bytes() == (
            CELL_CULTURE_V2.read_bytes()
        )
        assert (reopened.path / "presets" / "base.yaml").read_bytes() == (
            BASE_V3.read_bytes()
        )

        # Three additive columns plus the new stock kind and its view.
        assert column_names(reopened, "stock_cell_vial") == {
            "id",
            "kind",
            "passage",
            "medium",
            "freezing_medium",
            "cells_per_vial",
            "dmso_pct",
            "selection",
            "mycoplasma",
            "mycoplasma_tested_on",
        }
        assert {
            "stock_cell_biosample",
            "v_stock_cell_biosample",
        } <= table_names(reopened)
        # Every pre-step row survived the content swap.
        assert row_count(reopened, "stock_cell_vial") == 1
        assert row_count(reopened, "stock_cell_pellet") == 1
        row = reopened.driver.query(
            "SELECT `passage`, `dmso_pct`, `mycoplasma` FROM `stock_cell_vial` "
            "WHERE `id` = %s",
            (vial["id"],),
        )[0]
        assert (row["passage"], float(row["dmso_pct"])) == (7, 10.0)
        # Nothing sets the new fields: the enum default is the v2 default.
        assert row["mycoplasma"] == "not_tested"
        assert row_count(reopened, "stock_cell_biosample") == 0

        # One commit with the contract message, tagged at the pre-step commit.
        assert commit_count(reopened) == commits_before + 1
        head_after = head(reopened)
        assert head_after != head_before
        assert commit_message(reopened, head_after) == (
            "migrate(ledger): cell_culture 1 -> 2"
        )
        assert tags(reopened) == {"pre-migrate-cell_culture-1": head_before}

        # The new kind is usable and its status set is the base ``tube`` set.
        biosample = reopened.stocks.add(
            "cell_biosample",
            entity=line["id"],
            values={"sample_type": "dna", "collected_on": "2026-10-02"},
            aliquots=1,
            quantity=1,
            unit="tube",
        )
        assert reopened.schema.statuses_for("cell_biosample") == [
            "pending",
            "stored",
            "missing",
            "consumed",
        ]
        assert reopened.driver.query(
            "SELECT `sample_type` FROM `stock_cell_biosample` WHERE `id` = %s",
            (biosample["id"],),
        ) == [{"sample_type": "dna"}]

        # tm check runs the regenerated v2 tests; the schema plan is empty.
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        assert "OK:" in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses (cell_culture is already 2) ------------------
    again = run_python(CELL_CULTURE_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[cell_culture] 2, expected 1" in (
        again.stdout + again.stderr
    )
    assert head(ledger) != head_after_migration  # the test's own biosample write
    assert commit_message(ledger, head_after_migration) == (
        "migrate(ledger): cell_culture 1 -> 2"
    )


def test_cell_culture_1_to_2_refuses_a_ledger_without_cell_culture(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """A molbio-v2 ledger has no cell_culture counter: molbio 2 -> 3 comes first."""
    ledger = molbio_v2_ledger(
        embedded_ledger_factory, tmp_path / "molbio-v2-presets", name="no-cell-culture"
    )
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    copies_before = {
        name: (ledger.path / "presets" / name).read_bytes()
        for name in ("molbio.yaml", "base.yaml")
    }

    for flags in (["--dry-run"], []):
        result = run_python(
            CELL_CULTURE_1_TO_2, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        # The shared runner refuses before the step's own plan runs: the ledger
        # has no cell_culture counter at all (the cell kinds are still inside
        # molbio v2).  The step README names molbio/2-to-3 as the way in.
        assert "no preset_versions[cell_culture]" in output
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        assert "stock_cell_biosample" not in table_names(ledger)
        for name, data in copies_before.items():
            assert (ledger.path / "presets" / name).read_bytes() == data, name
