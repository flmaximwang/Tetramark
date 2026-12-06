"""migration/spec/3-to-4: per-stock-kind status sets and forced events.
"""

from __future__ import annotations

import yaml

from tetramark import __version__
from tetramark.schema.ddl import view_statements

from ._helpers import (
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    row_count,
    tm_check,
    expected_installed_tests,
    SPEC_3_TO_4,
    spec3_ledger,
    config_payload,
)


def test_spec_3_to_4_migrates_statuses_forced_and_views(
    ledger_factory, script_env: dict[str, str]
) -> None:
    ledger, _stock = spec3_ledger(ledger_factory)
    assert "statuses" in config_payload(ledger)
    assert "forced" not in column_names(ledger, "aliquot_event")

    head_before = head(ledger)
    commits_before = commit_count(ledger)
    view_count = len(view_statements(ledger.schema))

    dry = run_python(SPEC_3_TO_4, "--ledger", str(ledger.path), "--dry-run", env=script_env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: spec 3 -> 4" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-spec-3'" in dry.stdout
    assert "ADD COLUMN `forced`" in dry.stdout
    assert "DROP CHECK `ck_aliquot_status`" in dry.stdout
    assert dry.stdout.count("CREATE VIEW") == view_count
    assert "'spec_version', '4'" in dry.stdout
    # Dry run writes nothing — including the legacy key in ledger.yaml.
    assert "statuses" in config_payload(ledger)
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}

    applied = run_python(SPEC_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): spec 3 -> 4" in applied.stdout

    ledger.read_meta()
    assert ledger.meta["spec_version"] == "4"
    assert ledger.meta["tetramark_version"] == __version__
    assert ledger.meta["fingerprint"] == ledger.schema.fingerprint()
    assert "statuses" not in config_payload(ledger)
    assert "statuses" not in (yaml.safe_load(ledger.meta["ledger_yaml"]) or {})
    assert "forced" in column_names(ledger, "aliquot_event")
    assert "aliquots_in_stock" in column_names(ledger, "v_stock_lot")
    assert row_count(ledger, "dolt_tests") == expected_installed_tests(ledger)

    checks = ledger.driver.query(
        "SELECT `constraint_name` AS `name` FROM "
        "`information_schema`.`table_constraints` "
        "WHERE `table_schema` = DATABASE() AND `table_name` = 'aliquot' "
        "AND `constraint_type` = 'CHECK'"
    )
    assert checks == []
    assert commit_count(ledger) == commits_before + 1
    assert commit_message(ledger, head(ledger)) == "migrate(ledger): spec 3 -> 4"
    assert tags(ledger) == {"pre-migrate-spec-3": head_before}

    checked = tm_check(ledger)
    assert checked.exit_code == 0, checked.output
    assert "FAIL" not in checked.output

    again = run_python(SPEC_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "spec_version 4, expected 3" in again.stdout + again.stderr


def test_spec_3_to_4_refuses_a_custom_status_list_and_writes_nothing(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    custom = ["pending", "stored", "quarantined"]
    ledger, _stock = spec3_ledger(embedded_ledger_factory, statuses=custom)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    config_before = (ledger.path / "ledger.yaml").read_bytes()

    for flags in (["--dry-run"], []):
        result = run_python(
            SPEC_3_TO_4, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "refusing to migrate spec 3 -> 4" in output
        assert "quarantined" in output
        assert "status_set" in output
        assert "nothing was written" in output
        # Nothing was written: no commit, no tag, ledger.yaml byte-identical.
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        assert (ledger.path / "ledger.yaml").read_bytes() == config_before


def test_spec_3_to_4_refuses_an_aliquot_status_outside_its_stock_kind_set(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    ledger, stock = spec3_ledger(embedded_ledger_factory)
    alq = stock["aliquots"][0]
    # A real row whose status is not in the set the upgraded preset declares.
    ledger.driver.execute(
        "UPDATE `aliquot` SET `status` = 'missing' WHERE `id` = %s", (alq,)
    )
    ledger.driver.commit("test: a status the new set no longer knows")
    ledger.read_meta()
    # Remove ``missing`` from the ledger's own tube copy (as a wave-10 local
    # preset edit would); the step opens that copy, so the row is out of set.
    preset_copy = ledger.path / "presets" / "base.yaml"
    document = yaml.safe_load(preset_copy.read_text(encoding="utf-8"))
    document["status_sets"]["tube"].pop("missing")
    document["status_sets"]["tube"]["stored"]["to"] = ["consumed"]
    document["status_sets"]["tube"]["pending"]["to"] = ["stored", "consumed"]
    preset_copy.write_text(
        yaml.safe_dump(document, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    result = run_python(SPEC_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "refusing to migrate spec 3 -> 4" in output
    assert f"{alq} (lot): missing" in output
    assert "Nothing was written" in output
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    # The legacy ledger.yaml was restored too.
    assert "statuses" in config_payload(ledger)
