"""migration/presets/library/1-to-2: the second preset counter bump.
"""

from __future__ import annotations

import json
from pathlib import Path

from ._helpers import BASE_V3, run_python, LIBRARY_1_TO_2, write_library_v1_presets


def test_library_1_to_2_bumps_its_counter_after_base(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    ledger = embedded_ledger_factory(
        [write_library_v1_presets(tmp_path / "library-v1-presets")],
        name="library-v1",
        id_prefix="77",
    )
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'preset_versions'",
        (json.dumps({"base": 2, "library": 1}),),
    )
    ledger.driver.commit("test: record the old library counter")
    ledger.read_meta()

    applied = run_python(LIBRARY_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): library 1 -> 2" in applied.stdout
    ledger.read_meta()
    assert json.loads(ledger.meta["preset_versions"]) == {
        "base": 2,
        "library": 2,
    }
    assert ledger.schema.statuses_for("copy")[1] == "stored"
    # The step installs the frozen base v3, not the repository's v4 copy.
    assert (ledger.path / "presets" / "base.yaml").read_bytes() == BASE_V3.read_bytes()
