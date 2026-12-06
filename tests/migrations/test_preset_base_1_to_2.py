"""migration/presets/base/1-to-2: the first counter bump and its views.
"""

from __future__ import annotations

import json

from tetramark.schema.ddl import view_statements

from conftest import REPO_PRESETS

from ._helpers import (
    BASE_V2,
    BASE_V3,
    base_v2_schema,
    run_python,
    head,
    commit_count,
    tags,
    tm_check,
    reload_schema,
    BASE_1_TO_2,
)


def test_base_1_to_2_bumps_the_counter_and_recreates_the_views(
    ledger_factory, script_env: dict[str, str]
) -> None:
    ledger = ledger_factory([BASE_V3], name="base-v1", id_prefix="77")
    item = ledger.entities.add("item", name="alpha")
    ledger.stocks.add("lot", entity=item["id"], values={"supplier": "acme"})
    # Pretend the ledger's metadata still records base 1 (the copy is current).
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'preset_versions'",
        (json.dumps({"base": 1}),),
    )
    ledger.driver.commit("test: record the old base counter")
    ledger.read_meta()

    head_before = head(ledger)
    commits_before = commit_count(ledger)
    # The step installs the frozen base v2, so the plan recreates v2's views
    # (one box kind fewer than the base v3 copy this ledger started on).
    view_count = len(view_statements(base_v2_schema()))

    dry = run_python(BASE_1_TO_2, "--ledger", str(ledger.path), "--dry-run", env=script_env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: base 1 -> 2" in dry.stdout
    assert dry.stdout.count("CREATE VIEW") == view_count
    assert head(ledger) == head_before
    assert tags(ledger) == {}

    applied = run_python(BASE_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): base 1 -> 2" in applied.stdout

    reload_schema(ledger)
    assert json.loads(ledger.meta["preset_versions"]) == {"base": 2}
    assert ledger.schema.preset_versions == {"base": 2}
    assert ledger.meta["fingerprint"] == ledger.schema.fingerprint()
    assert (ledger.path / "presets" / "base.yaml").read_bytes() == BASE_V2.read_bytes()
    assert commit_count(ledger) == commits_before + 1
    assert tags(ledger) == {"pre-migrate-base-1": head_before}
    checked = tm_check(ledger)
    assert checked.exit_code == 0, checked.output

    again = run_python(BASE_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[base] 2, expected 1" in again.stdout + again.stderr


def test_preset_step_refuses_before_spec_4(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    ledger = embedded_ledger_factory(
        [REPO_PRESETS / "base.yaml"], name="base-spec3", id_prefix="77"
    )
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '3' WHERE `key` = 'spec_version'"
    )
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'preset_versions'",
        (json.dumps({"base": 1}),),
    )
    ledger.driver.commit("test: spec 3 with an old base counter")
    ledger.read_meta()
    head_before = head(ledger)

    result = run_python(BASE_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "refusing to migrate base 1 -> 2" in output
    assert "migration/spec/3-to-4" in output
    assert head(ledger) == head_before
