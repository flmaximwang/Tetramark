"""migration/presets/base/2-to-3: the incubator kind.
"""

from __future__ import annotations

import json
from pathlib import Path

from tetramark.core.ledger import open as open_ledger

from ._helpers import (
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    table_names,
    tm_check,
    MOLBIO_2_TO_3,
    BASE_2_TO_3,
    MOLBIO_V3_VERSIONS,
    molbio_v2_ledger,
    seed_molbio_v2,
    molbio_row_counts,
)


def test_base_2_to_3_adds_the_incubator_kind(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Ticket 27: base v3's slotless incubator is additive and idempotent."""
    ledger = molbio_v2_ledger(
        embedded_ledger_factory, tmp_path / "molbio-v2-presets", name="base-v2"
    )
    seed_molbio_v2(ledger)
    counts_before = molbio_row_counts(ledger)
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    dry = run_python(
        BASE_2_TO_3, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: base 2 -> 3" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-base-2'" in dry.stdout
    assert "box_incubator" in dry.stdout
    assert head(ledger) == head_before
    assert tags(ledger) == {}

    applied = run_python(BASE_2_TO_3, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): base 2 -> 3" in applied.stdout

    reopened = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        # Only base's counter is bumped: molbio's own step records molbio/parts.
        assert json.loads(reopened.meta["preset_versions"]) == {
            "base": 3,
            "molbio": 2,
        }
        tables = table_names(reopened)
        # Spec 5: the kind has a table but no v_box_<kind> view; each box
        # gets its own view instead.
        assert "box_incubator" in tables
        assert "v_box_incubator" not in tables
        assert molbio_row_counts(reopened) == counts_before
        # Exactly one commit, with the contract message and the restore tag.
        assert commit_count(reopened) == commits_before + 1
        assert commit_message(reopened, head(reopened)) == "migrate(ledger): base 2 -> 3"
        assert tags(reopened) == {"pre-migrate-base-2": head_before}
        # The new box kind is usable: a slotless incubator holds boxes/vials.
        box = reopened.boxes.add("incubator", "INC-1")
        assert reopened.driver.query(
            "SELECT `name`, `kind` FROM `box` WHERE `id` = %s", (box["id"],)
        ) == [{"name": "INC-1", "kind": "incubator"}]
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
    finally:
        reopened.close()

    again = run_python(BASE_2_TO_3, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[base] 3, expected 2" in again.stdout + again.stderr

    # The molbio step still runs afterwards and only bumps its own counters.
    molbio_after = run_python(
        MOLBIO_2_TO_3, "--ledger", str(ledger.path), env=script_env
    )
    assert molbio_after.returncode == 0, molbio_after.stdout + molbio_after.stderr
    reopened = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        assert json.loads(reopened.meta["preset_versions"]) == {
            **MOLBIO_V3_VERSIONS,
            "base": 3,
        }
        assert reopened.check_fingerprint(warn=False) is True
    finally:
        reopened.close()
