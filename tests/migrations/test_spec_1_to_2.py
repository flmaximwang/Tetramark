"""migration/spec/1-to-2: alias_list, spec 2 and one commit.
"""

from __future__ import annotations

import warnings

from tetramark import __version__
from tetramark.core.ledger import open as open_ledger
from tetramark.schema.ddl import view_statements
from tetramark.schema.diff import plan
import tetramark.schema.model as model

from conftest import PRESETS

from ._helpers import (
    MIGRATE_SCRIPT,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    columns_by_table,
    downgrade_to_spec1,
    seed,
    tm_check,
)


def test_spec_1_to_2_migrates_views_meta_tag_in_one_commit(
    ledger_factory, script_env: dict[str, str]
) -> None:
    """Verify bullet 1: alias_list, spec 2, one commit, tag, check, refuse."""
    ledger = ledger_factory([PRESETS / "base"])
    seed(ledger)
    downgrade_to_spec1(ledger)
    view_count = len(view_statements(ledger.schema))
    assert "alias_list" not in column_names(ledger, "v_entity_item")

    head_before = head(ledger)
    commits_before = commit_count(ledger)
    # The generated dolt_tests do not inspect view columns, so check is clean
    # before the step as well (documented in the step README).
    pre_check = tm_check(ledger)
    assert pre_check.exit_code == 0, pre_check.output
    assert "FAIL" not in pre_check.output

    result = run_python(
        MIGRATE_SCRIPT, "--ledger", str(ledger.path), env=script_env
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "migrate(ledger): spec 1 -> 2" in result.stdout
    assert "pre-migrate-spec-1" in result.stdout

    # -- the views now carry the alias columns --------------------------
    views = list(view_statements(ledger.schema))
    columns = columns_by_table(ledger, [statement.name for statement in views])
    for statement in views:
        expected = (
            "occupant_alias_list"
            if statement.name == "v_box_slots"
            else "alias_list"
        )
        assert expected in columns[statement.name], statement.name
    rows = ledger.driver.query("SELECT `alias_list` FROM `v_entity_item`")
    assert [row["alias_list"] for row in rows] == ["ALPHA-AC;ZED-ALIAS"]

    # -- metadata bumped in the same commit ----------------------------
    ledger.read_meta()
    assert ledger.meta["spec_version"] == "2"
    assert ledger.meta["tetramark_version"] == __version__
    assert ledger.meta["fingerprint"] == ledger.schema.fingerprint()

    # -- exactly one commit, with the contract message -----------------
    assert commit_count(ledger) == commits_before + 1
    head_after = head(ledger)
    assert head_after != head_before
    assert commit_message(ledger, head_after) == "migrate(ledger): spec 1 -> 2"

    # -- the tag points at the pre-migration commit --------------------
    assert tags(ledger) == {"pre-migrate-spec-1": head_before}

    # -- tm check is clean ---------------------------------------------
    checked = tm_check(ledger)
    assert checked.exit_code == 0, checked.output
    assert "FAIL" not in checked.output
    assert "OK:" in checked.output

    # -- a second run refuses (counter is 2, not 1) --------------------
    again = run_python(
        MIGRATE_SCRIPT, "--ledger", str(ledger.path), env=script_env
    )
    assert again.returncode == 1, again.stdout + again.stderr
    assert "refusing to run migration spec 1 -> 2" in again.stdout + again.stderr
    assert "spec_version 2, expected 1" in again.stdout + again.stderr
    assert head(ledger) == head_after


def test_spec_1_to_2_dry_run_prints_sql_and_writes_nothing(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    """Verify bullet 3: ``--dry-run`` writes nothing (Dolt HEAD unchanged)."""
    ledger = embedded_ledger_factory([PRESETS / "base"])
    seed(ledger)
    downgrade_to_spec1(ledger)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    view_count = len(view_statements(ledger.schema))

    result = run_python(
        MIGRATE_SCRIPT,
        "--ledger",
        str(ledger.path),
        "--dry-run",
        env=script_env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "dry run:" in result.stdout
    assert result.stdout.count("CREATE VIEW") == view_count
    assert result.stdout.count("DROP VIEW IF EXISTS") == view_count
    assert "CALL DOLT_TAG('pre-migrate-spec-1'" in result.stdout
    assert "'spec_version', '2'" in result.stdout

    # Nothing was written.
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    ledger.read_meta()
    assert ledger.meta["spec_version"] == "1"
    assert "alias_list" not in column_names(ledger, "v_entity_item")


def test_current_tm_opens_a_spec_1_ledger_with_a_fingerprint_warning(
    ledger_factory,
) -> None:
    """No refusal: a stale fingerprint, an upgrade hint, entity writes allowed."""
    ledger = ledger_factory([PRESETS / "base"])
    downgrade_to_spec1(ledger)
    spec1_head = head(ledger)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        reopened = open_ledger(ledger.path)
    try:
        messages = [str(item.message) for item in caught]
        assert any("fingerprint does not match" in text for text in messages), messages
        assert any(
            f"ledger is spec 1, tm is spec {model.SPEC_VERSION}: "
            "follow migration/spec/1-to-2" in text
            for text in messages
        ), messages
        assert reopened.warnings  # collected on the ledger too
        assert reopened.check_fingerprint(warn=False) is False
        # Opening does not rewrite, refuse or upgrade anything.
        assert reopened.meta["spec_version"] == "1"
        assert head(reopened) == spec1_head
        # Notices only: neither warning refuses or upgrades anything.
        current = plan(reopened)
        assert current.destructive == []
        assert current.meta_stale is True
        actions = {(step.action, step.name) for step in current.steps}
        assert ("drop_view", "v_entity_item") in actions
        assert ("create_view", "v_entity_item") in actions
        # ... and a write is not refused either (the guard does not exist yet).
        created = reopened.entities.add("item", name="written-at-spec-1")
        assert created["id"]
        assert head(reopened) != spec1_head
    finally:
        reopened.close()
